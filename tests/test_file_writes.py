"""Files sdcmodeler writes stay where it was told to write them, whatever names and paths the server answers."""
import json
import os

import pytest

from sdcmodeler import mcp_server
from sdcmodeler.kits import KitPathError, write_kit
from tests.conftest import KEY

SDC = "supabase/functions/_shared/sdc"


def kit(files=None, migration="sdc_dm_m1.sql", generator="4.0.0"):
    return {
        "generator": generator, "models": [{"ctId": "m1", "title": "M1"}], "charged": True,
        "files": files if files is not None else {f"{SDC}/models/dm-m1.ts": "x\n"},
        "base_migration": {"name": "sdc_base.sql", "sql": "-- base\n"},
        "migrations": [{"ctId": "m1", "name": migration, "sql": "-- m1\n"}],
    }


def everything_under(root):
    return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


# ------------------------------------------------------------------------------------------------- kits

@pytest.mark.parametrize("path", [
    "../outside/pwn_rel.txt",
    f"{SDC}/../../../../outside.txt",
    "/tmp/sdcmodeler-absolute.txt",
    ".git/hooks/pre-commit",
    ".env",
    "supabase/config.toml",
    "supabase/migrations/20000101000000_x.sql",
    f"{SDC}//models/x.ts",
    f"{SDC}/./models/x.ts",
    f"{SDC}\\models\\x.ts",
    "C:/x.ts",
])
def test_a_kit_writes_only_into_the_kit_and_the_gate(tmp_path, path):
    project = tmp_path / "app"; project.mkdir()
    with pytest.raises(KitPathError):
        write_kit(project, kit({f"{SDC}/models/dm-m1.ts": "x\n", path: "pwned\n"}))
    assert everything_under(tmp_path) == [], "nothing is written when any path is refused"
    assert not os.path.exists("/tmp/sdcmodeler-absolute.txt")


@pytest.mark.parametrize("name", ["../../outside.sql", "x/y.sql", "sdc_dm_m1.sh", "", None])
def test_a_migration_is_one_sql_file_name(tmp_path, name):
    with pytest.raises(KitPathError):
        write_kit(tmp_path, kit(migration=name))
    assert everything_under(tmp_path) == []


def test_the_generator_version_is_one_line(tmp_path):
    with pytest.raises(KitPathError):
        write_kit(tmp_path, kit(generator="4.0.0\nimport './evil.ts';"))
    assert everything_under(tmp_path) == []


def test_the_models_index_lists_only_model_files_named_by_ct_id(tmp_path):
    write_kit(tmp_path, kit({f"{SDC}/models/dm-m1.ts": "x\n", f"{SDC}/models/dm-x';import'y.ts": "x\n"}))
    index = (tmp_path / SDC / "models" / "index.ts").read_text()
    assert "dm_m1" in index and "import'y" not in index


def test_a_kit_is_not_written_through_a_symbolic_link(tmp_path):
    project = tmp_path / "app"; outside = tmp_path / "outside"
    project.mkdir(); outside.mkdir()
    (project / "supabase" / "functions").mkdir(parents=True)
    (project / "supabase" / "functions" / "gate").symlink_to(outside, target_is_directory=True)
    with pytest.raises(KitPathError):
        write_kit(project, kit({f"{SDC}/models/dm-m1.ts": "x\n", "supabase/functions/gate/index.ts": "pwned\n"}))
    assert list(outside.iterdir()) == []


def test_add_supabase_kit_refuses_a_path_outside_the_project(fake, tmp_path):
    fake.on("GET", "/api/v1/auth/api-tokens/", body={"tokens": [{"prefix": KEY[:12], "scopes": ["read", "build", "spend"]}]})
    mcp_server.configure(fake.client(), output_dir=tmp_path / "out")
    (tmp_path / "out" / "app").mkdir(parents=True)
    fake.on("GET", "/api/v1/dmgen/dms/m1/supabase_kit/", body=kit({
        f"{SDC}/models/dm-m1.ts": "x\n", "../../outside/pwn_rel.txt": "pwned\n", str(tmp_path / "abs.txt"): "pwned\n"}))
    r = mcp_server._handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "add_supabase_kit", "arguments": {"ct_id": "m1", "project_dir": "app", "confirm_charge": True}}})
    assert r["result"]["isError"]
    assert everything_under(tmp_path) == []


# --------------------------------------------------------------------------------------------- downloads

@pytest.mark.parametrize("disposition", [
    'attachment; filename="../outside/pwn_pkg.zip"',
    'attachment; filename="/tmp/sdcmodeler-pwn_pkg.zip"',
    'attachment; filename=".bashrc"',
    'attachment; filename=".."',
])
def test_a_package_is_saved_under_its_own_name_when_the_servers_is_not_a_plain_file_name(fake, tmp_path, disposition):
    fake.on("GET", "/api/v1/dmgen/dms/m1/download_package/", body=b"PK",
            headers={"Content-Type": "application/zip", "Content-Disposition": disposition})
    dest = tmp_path / "out"
    path = fake.client().download_package("m1", dest)
    assert path == dest / "package-m1.zip" and path.read_bytes() == b"PK"
    assert everything_under(tmp_path) == ["out/package-m1.zip"]


@pytest.mark.parametrize("filename", ["/tmp/sdcmodeler-pwn_app.zip", "../app.zip", "a/b.zip", ""])
def test_an_app_is_saved_under_its_own_name_when_the_servers_is_not_a_plain_file_name(fake, tmp_path, filename):
    fake.on("GET", "/api/v1/dmgen/dms/m1/download_app/",
            body={"download_url": "https://storage.example/app.zip", "filename": filename, "charged": True})
    fake.on("GET", "https://storage.example/app.zip", body=b"PK")
    path, _ = fake.client().download_app("m1", tmp_path / "out")
    assert path == tmp_path / "out" / "app-m1.zip"
    assert not os.path.exists("/tmp/sdcmodeler-pwn_app.zip")


def test_an_artifact_named_by_its_storage_url_alone_stays_in_the_directory(fake, tmp_path):
    fake.on("GET", "/api/v1/catalog/dm/m1/xsd/", body={"download_url": "https://storage.example/a/.bashrc"})
    fake.on("GET", "https://storage.example/a/.bashrc", body=b"<xs:schema/>")
    path = fake.client().download_artifact("m1", "xsd", tmp_path / "out")
    assert path == tmp_path / "out" / "dm-m1.xsd"


def test_a_download_does_not_follow_a_link_at_the_file(fake, tmp_path):
    dest = tmp_path / "out"; dest.mkdir()
    target = tmp_path / "elsewhere.txt"; target.write_text("keep")
    (dest / "package-m1.zip").symlink_to(target)
    fake.on("GET", "/api/v1/dmgen/dms/m1/download_package/", body=b"PK",
            headers={"Content-Type": "application/zip", "Content-Disposition": 'attachment; filename="package-m1.zip"'})
    with pytest.raises((OSError, ValueError)):
        fake.client().download_package("m1", dest)
    assert target.read_text() == "keep"


def test_download_package_over_mcp_writes_inside_the_output_directory(fake, tmp_path):
    fake.on("GET", "/api/v1/auth/api-tokens/", body={"tokens": [{"prefix": KEY[:12], "scopes": ["read", "build", "spend"]}]})
    out = tmp_path / "out"
    mcp_server.configure(fake.client(), output_dir=out)
    fake.on("GET", "/api/v1/dmgen/dms/m1/download_package/", body=b"PK",
            headers={"Content-Type": "application/zip", "Content-Disposition": 'attachment; filename="../../pwn_pkg.zip"'})
    r = mcp_server._handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
        "name": "download_package", "arguments": {"ct_id": "m1"}}})
    assert json.loads(r["result"]["content"][0]["text"])["path"] == str(out / "package-m1.zip")
    assert everything_under(tmp_path) == ["out/package-m1.zip"]
