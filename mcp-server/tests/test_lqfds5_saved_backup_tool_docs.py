"""Bead enhancedchannelmanager-lqfds.5: the saved-backup tools say a .zip can be DBAS.

A type=zip row in list_saved_backups is either a full backup (create_backup,
POST /api/backup/save) or a DBAS artifact (create_dbas_backup, the DBAS
Backup task). The list cannot tell them apart. restore_backup only takes the
full backup; a DBAS artifact restores through restore_dbas_backup_saved.
delete_saved_backup deletes either extension, not only YAML.
"""


def _tools():
    from mcp.server.fastmcp import FastMCP
    from tools.system import register

    mcp = FastMCP("test")
    register(mcp)
    return {tool.name: " ".join(tool.description.split()) for tool in mcp._tool_manager.list_tools()}


def test_list_saved_backups_names_both_zip_kinds():
    doc = _tools()["list_saved_backups"]
    assert "create_dbas_backup" in doc
    assert "create_backup" in doc
    assert "restore_dbas_backup_saved" in doc


def test_restore_backup_points_dbas_artifacts_elsewhere():
    doc = _tools()["restore_backup"]
    assert "restore_dbas_backup_saved" in doc


def test_delete_saved_backup_is_not_yaml_only():
    doc = _tools()["delete_saved_backup"]
    assert "Delete a saved YAML backup file" not in doc
    assert ".zip" in doc
