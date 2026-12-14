import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path

from repo_research.eval_workspace import audit_workspace


def filter_policy_access():
    if os.name != "nt":
        return {"supported_host": False}
    engine = ctypes.WinDLL("fwpuclnt.dll")
    engine.FwpmEngineOpen0.argtypes = (wintypes.LPCWSTR, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p,
                                       ctypes.POINTER(wintypes.HANDLE))
    engine.FwpmEngineOpen0.restype = wintypes.DWORD
    engine.FwpmTransactionBegin0.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    engine.FwpmTransactionBegin0.restype = wintypes.DWORD
    for function in (engine.FwpmEngineClose0, engine.FwpmTransactionAbort0):
        function.argtypes = (wintypes.HANDLE,)
        function.restype = wintypes.DWORD

    handle = wintypes.HANDLE()
    status = {"supported_host": True,
              "engine_open_error": engine.FwpmEngineOpen0(None, 10, None, None, ctypes.byref(handle))}
    if status["engine_open_error"] == 0:
        try:
            status["write_transaction_error"] = engine.FwpmTransactionBegin0(handle, 0)
            if status["write_transaction_error"] == 0:
                status["abort_without_changes_error"] = engine.FwpmTransactionAbort0(handle)
        finally:
            engine.FwpmEngineClose0(handle)
    return status


def baseline_packages(package_root):
    manifest = json.loads((package_root / "package.json").read_bytes())
    lock = json.loads((package_root / "package-lock.json").read_bytes())["packages"]
    packages = {}
    for name, version in manifest["dependencies"].items():
        key = f"node_modules/{name}"
        locked = lock[key]
        if locked["version"] != version or not locked.get("integrity"):
            raise ValueError(f"missing locked version or digest for {name}")
        metadata = package_root / key / "package.json"
        observed = json.loads(metadata.read_bytes())["version"] if metadata.is_file() else None
        packages[name] = {"locked_version": version, "installed_version": observed, "version_matches": observed == version}
    return packages


def main():
    parser = argparse.ArgumentParser(description="Inspect prerequisites without starting an external evaluator.")
    parser.add_argument("workspace")
    parser.add_argument("--data-dir", type=Path, default=Path(".data"))
    args = parser.parse_args()
    snapshots = audit_workspace(args.data_dir, args.workspace)
    packages = baseline_packages(Path(__file__).resolve().parents[1] / "evals" / "external")
    policy = filter_policy_access()
    prerequisites = (snapshots["unchanged"] and all(row["version_matches"] for row in packages.values())
                     and policy.get("write_transaction_error") == 0
                     and policy.get("abort_without_changes_error") == 0)
    print(json.dumps({"workspace_audit": snapshots, "packages": packages, "windows_filter_policy": policy,
                      "prerequisites_met": prerequisites, "isolated_launch_verified": False}, indent=2))
    return 0 if prerequisites else 1


if __name__ == "__main__":
    raise SystemExit(main())
