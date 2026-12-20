"""Compatibility boundary for the retired cross-account transfer commands."""

from workflow_admin import project_issues


def check_available(config, api):
    for item in project_issues(config, api):
        meta = item.get("metadata") or {}
        if meta.get("mtw_admin_transfer"):
            raise ValueError("发现旧管理员移交记录，保留原记录，禁止接管")
        if meta.get("mtw_dispatcher_id"):
            raise ValueError("项目已有管理员 CONTROL，禁止重复安装")


def switch_admin(*args, **kwargs):
    raise ValueError("管理员归属不可转移，禁止交出、换权或接管现有工作流")


# Older callers must stop before they can mutate a rule or revoke access.
release = regrant = accept = switch_admin
