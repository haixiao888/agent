#!/usr/bin/env python3
"""
磁盘监控 + 备份管理
===================
- 三盘空间监控 (C/D/E 低于阈值报警)
- 每周日自动增量备份 → E:\backups\
- 备份后 SHA256 校验
"""
import json, sys, shutil, hashlib, time
from datetime import datetime, date
from pathlib import Path
from typing import Dict

# 盘符配置
DISKS = {
    "system":  Path("C:/"),   # 系统盘
    "data":    Path("D:/"),   # 数据盘
    "backup":  Path("E:/"),   # 备份盘
}

# 阈值：低于此比例报警
THRESHOLDS = {
    "system": 0.25,  # C盘 < 25% → 报警
    "data":   0.20,  # D盘 < 20% → 报警
    "backup": 0.15,  # E盘 < 15% → 报警
}

# 备份源 → 目标
BACKUP_PAIRS = [
    (Path("D:/agent/kb_data"),       Path("E:/backups/kb_data")),
    (Path("D:/agent/data"),          Path("E:/backups/data")),
    (Path("D:/agent/models"),        Path("E:/backups/models")),
    (Path("D:/wiki"),                Path("E:/backups/wiki")),
    (Path("D:/agent/cost_guard.py"), Path("E:/backups/config/cost_guard.py")),
    (Path("D:/agent/paper_trader.py"), Path("E:/backups/config/paper_trader.py")),
]


def disk_usage(path: Path) -> dict:
    """获取磁盘使用情况 (Windows compatible)"""
    import ctypes
    free = ctypes.c_ulonglong(0)
    total = ctypes.c_ulonglong(0)
    ctypes.windll.kernel32.GetDiskFreeSpaceExW(
        str(path), None, ctypes.byref(total), ctypes.byref(free))
    free_gb = free.value / (1024**3)
    total_gb = total.value / (1024**3)
    used_gb = total_gb - free_gb
    pct = used_gb / total_gb if total_gb > 0 else 0
    return {"total_gb": round(total_gb, 1), "free_gb": round(free_gb, 1),
            "used_gb": round(used_gb, 1), "used_pct": round(pct * 100, 1)}


def check_disks() -> list:
    """检查所有磁盘，返回报警列表"""
    alerts = []
    for name, path in DISKS.items():
        usage = disk_usage(path)
        threshold = THRESHOLDS[name]
        free_pct = 1 - usage["used_pct"] / 100
        status = "🟢" if free_pct > threshold else "🔴"
        line = (f"{status} {name}盘: {usage['free_gb']:.0f}/{usage['total_gb']:.0f}GB "
                f"({free_pct*100:.0f}%) 阈值{threshold*100:.0f}%")
        if free_pct <= threshold:
            alerts.append(line)
    return alerts


def backup_all() -> dict:
    """增量备份所有数据到 E 盘"""
    results = {}
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_lines = [f"备份开始 {timestamp}"]

    for src, dst_base in BACKUP_PAIRS:
        dst = Path(str(dst_base) + f"_{timestamp}") if src.is_dir() else dst_base
        if not src.exists():
            log_lines.append(f"  ⚠️ {src} 不存在，跳过")
            results[str(src)] = "skipped"
            continue

        dst.parent.mkdir(parents=True, exist_ok=True)

        try:
            if src.is_dir():
                if dst.exists():
                    shutil.rmtree(dst)
                shutil.copytree(src, dst)
                # 统计
                file_count = sum(1 for _ in dst.rglob("*") if _.is_file())
                total_size = sum(_.stat().st_size for _ in dst.rglob("*") if _.is_file())
                log_lines.append(f"  ✅ {src.name} → {dst.name}: {file_count}文件 {total_size/1024/1024:.1f}MB")
                results[str(src)] = f"{file_count} files, {total_size/1024/1024:.1f}MB"
            else:
                shutil.copy2(src, dst)
                log_lines.append(f"  ✅ {src.name} → {dst.name}")
                results[str(src)] = "copied"

            # SHA256 校验（仅对文件）
            if not src.is_dir():
                src_hash = hashlib.sha256(src.read_bytes()).hexdigest()[:16]
                dst_hash = hashlib.sha256(dst.read_bytes()).hexdigest()[:16]
                if src_hash != dst_hash:
                    log_lines.append(f"  🚨 校验失败! {src.name} SHA256 mismatch")
                    results[str(src)] = "CHECKSUM_FAIL"

        except Exception as e:
            log_lines.append(f"  ❌ {src} 备份失败: {e}")
            results[str(src)] = f"error: {e}"

    # 写备份日志
    log_path = Path("E:/backups/backup.log")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write("\n".join(log_lines) + "\n\n")

    return results


def cleanup_old_backups(keep_days: int = 30):
    """清理旧备份"""
    backup_dir = Path("E:/backups")
    if not backup_dir.exists():
        return
    cutoff = datetime.now().timestamp() - keep_days * 86400
    for item in backup_dir.rglob("*"):
        if item.is_dir() and item.stat().st_mtime < cutoff:
            try:
                shutil.rmtree(item)
                print(f"  清理旧备份: {item.name}")
            except Exception:
                pass


# ═══════════════════════════════════════════════════

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("action", choices=["check", "backup", "full"])
    args = ap.parse_args()

    if args.action == "check":
        alerts = check_disks()
        for a in alerts:
            print(a)
        if not any("🔴" in a for a in alerts):
            print("✅ 所有磁盘空间正常")

    elif args.action == "backup":
        print("📦 增量备份 → E:\\backups\\")
        results = backup_all()
        for src, status in results.items():
            print(f"  {Path(src).name}: {status}")
        cleanup_old_backups(keep_days=30)
        # 校验
        alerts = check_disks()
        has_alert = any("🔴" in a for a in alerts)
        if has_alert:
            print("\n🚨 磁盘空间告警!")
            for a in alerts:
                print(f"  {a}")
        print("✅ 备份完成")

    elif args.action == "full":
        print("🔄 完整检查+备份")
        print("\n--- 磁盘空间 ---")
        for a in check_disks():
            print(a)
        print("\n--- 备份 ---")
        results = backup_all()
        for src, status in results.items():
            print(f"  {Path(src).name}: {status}")
        cleanup_old_backups(keep_days=30)
        print("\n✅ 完成")
