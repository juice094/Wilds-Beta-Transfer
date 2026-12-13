#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""外观（重ね着）解锁位表工具 — GNU GPL-3.0

位索引公式（由上游作者 OranImp 提供并在本机验证）：

    index = gender * (SERIES.MAX * 5) + series * 5 + part

正式版 SERIES.MAX = 241（B 型从 1205 开始），Beta = 497（B 型从 2485 开始）。
因此跨版本不能逐字节抄，必须按上式重映射，否则 B 型会落进 Beta 未实现的区间。

用法：
  # 从正式版合并（自动重映射，保留 Beta 已有位）
  python appearance.py --from "…\\userdata\\<id>\\2246340\\remote\\win64_save\\data001Slot.bin"

  # 同上，但先清空 Beta 位表再写入（推荐用于清理旧版错误并集）
  python appearance.py --from "…" --rebuild

  # 按区间置位（上限取自 _MaxElement，Beta 为 5000）
  python appearance.py --range 0-4999

默认 dry-run，加 --apply 才写入；写前自动备份。
"""
import argparse
import datetime
import os
import re
import struct
import subprocess
import sys
from pathlib import Path

base = Path(__file__).resolve().parent
if str(base) not in sys.path:
    sys.path.insert(0, str(base))
import save_codec as sc

BETA_APPID = '3065170'
BETA_SLOTS = ('SS4_data002Slot.bin', 'SS4_data003Slot.bin', 'SS4_data004Slot.bin')
SRC_MAX = 241
DST_MAX = 497


def u(b, i):
    return struct.unpack_from('<I', b, i)[0]


def h(n):
    return sc.murmur3_32(n.encode())


def obj(b, i, depth=0):
    n = u(b, i)
    i += 8
    fields = {}
    for _ in range(n):
        k = u(b, i)
        t = u(b, i + 4)
        start = i
        i += 8
        i = skip(b, i, t)
        if depth == 0:
            fields[k] = (start, i, t)
    return i, fields


def skip(b, i, t):
    if t == 17:
        return obj(b, i, 1)[0]
    if t == 4294967295:
        et, es, n, _ = struct.unpack_from('<4I', b, i)
        i += 16
        if et in (17, 15):
            if u(b, i) == 0xffeeffee:
                i += 4 + 4 * n
            for _ in range(n):
                i = skip(b, i, et)
        else:
            if es in (8, 16):
                i = (i + es - 1) & -es
            i += es * n
    else:
        size = u(b, i)
        i += 4
        if t == 15:
            size *= 2
        elif size in (8, 16):
            i = (i + size - 1) & -size
        i += size
    return (i + 3) & -4


def steam_path():
    import winreg
    return Path(winreg.QueryValueEx(winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                                   r'Software\Valve\Steam'), 'SteamPath')[0])


def load_role(path, steamid=None):
    path = Path(path)
    if steamid is None:
        m = re.search(r'userdata[\\/](\d+)', str(path))
        if not m:
            raise SystemExit('无法从路径推断 SteamID，请用 --steamid 指定（17 位 SteamID64 或 10 位账号 ID）。')
        steamid = int(m.group(1))
    if steamid > 10 ** 12:
        steamid -= 76561197960265728
    sid = steamid + 76561197960265728
    p = sc.unpack_save(path.read_bytes(), sid)
    if u(p, 4) == 211:
        _, d = obj(p, 4)
        return p, d, sid
    if u(p, 28) == 3:
        i = 36
        for _ in range(3):
            end, d = obj(p, i)
            if u(p, d[h('Active')][0] + 12):
                return p, d, sid
            i = end
    raise SystemExit('无法识别的角色文件')


def flags_field(p, d):
    """返回 (位图数据偏移, 字节数, _MaxElement)。"""
    eq = d[h('_Equip')][0]
    _, sf = obj(p, eq + 8)
    fs = sf[h('_OuterArmorFlags')][0]
    _, sub = obj(p, fs + 8)
    vf = sub[h('_Value')][0]
    et, es, cnt, _ = struct.unpack_from('<4I', p, vf + 8)
    mf = sub[h('_MaxElement')][0]
    max_elem = u(p, mf + 12)
    return vf + 24, es * cnt, max_elem


def remap(i, src_max=SRC_MAX, dst_max=DST_MAX):
    blk = src_max * 5
    g, rem = divmod(i, blk)
    series, part = divmod(rem, 5)
    return g * dst_max * 5 + series * 5 + part


def game_running():
    try:
        out = subprocess.run(['tasklist', '/FI', 'IMAGENAME eq MonsterHunterWilds.exe'],
                             capture_output=True, text=True, timeout=10).stdout
        return 'MonsterHunterWilds.exe' in out
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--beta', help='Beta 角色存档路径（默认自动查找）')
    ap.add_argument('--from', dest='src', help='来源角色存档（正式版或另一份 Beta）')
    ap.add_argument('--range', help='置位区间，如 0-4999')
    ap.add_argument('--rebuild', action='store_true', help='先清空 Beta 位表再写入')
    ap.add_argument('--steamid', type=int, help='来源/Beta 的 SteamID（路径无线索时使用）')
    ap.add_argument('--src-max', type=int, default=SRC_MAX, help='来源 SERIES.MAX（默认 241）')
    ap.add_argument('--dst-max', type=int, default=DST_MAX, help='目标 SERIES.MAX（默认 497）')
    ap.add_argument('--apply', action='store_true', help='写回（默认 dry-run）')
    ap.add_argument('--force', action='store_true', help='游戏运行时仍继续')
    a = ap.parse_args()

    if not a.force and game_running():
        raise SystemExit('检测到游戏正在运行。请退出游戏后再试（或加 --force）。')

    if not a.beta:
        root = steam_path()
        found = None
        for user in sorted(p.name for p in (root / 'userdata').iterdir() if p.is_dir()):
            for name in BETA_SLOTS:
                f = root / 'userdata' / user / BETA_APPID / 'remote' / 'win64_save' / name
                if f.exists():
                    found = f
                    break
            if found:
                break
        if not found:
            raise SystemExit('未找到 Beta 存档，请用 --beta 指定')
        a.beta = str(found)
    a.beta = Path(a.beta)

    pb, db, sid = load_role(a.beta, a.steamid)
    off_b, len_b, max_b = flags_field(pb, db)
    before = sum(bin(x).count('1') for x in pb[off_b:off_b + len_b])
    print(f'Beta 位表：数据 {len_b} 字节，_MaxElement={max_b}，当前 {before} 位')

    q = bytearray(pb)
    if a.rebuild:
        q[off_b:off_b + len_b] = b'\x00' * len_b
        print('已清空 Beta 位表（--rebuild）')

    added = 0
    if a.src:
        pa, da, _ = load_role(a.src, a.steamid)
        off_a, len_a, max_a = flags_field(pa, da)
        src_bits = [i for i in range(max_a) if pa[off_a + i // 8] >> (i % 8) & 1]
        placed = 0
        for i in src_bits:
            j = remap(i, a.src_max, a.dst_max)
            if j >= max_b:
                continue
            idx, mask = off_b + j // 8, 1 << (j % 8)
            if not q[idx] & mask:
                q[idx] |= mask
                added += 1
            placed += 1
        print(f'来源 {len(src_bits)} 位（A/B 混排），按 {a.src_max}→{a.dst_max} 重映射，有效落位 {placed}，新增 {added}')
    if a.range:
        lo, hi = (int(x) for x in a.range.split('-'))
        if hi >= max_b:
            raise SystemExit(f'区间越界：上限 {max_b}（_MaxElement）')
        for bit in range(lo, hi + 1):
            idx, mask = off_b + bit // 8, 1 << (bit % 8)
            if not q[idx] & mask:
                q[idx] |= mask
                added += 1
        print(f'区间 {lo}-{hi} 置位完成')

    after = sum(bin(x).count('1') for x in q[off_b:off_b + len_b])
    print(f'新增 {added} 位，总计 {before} -> {after}')

    raw = sc.pack_save(bytes(q), sid)
    sc.unpack_save(raw, sid)
    print(f'重打包 {len(raw)} 字节，解包校验通过')

    if not a.apply:
        print('dry-run 结束，未写入。加 --apply 写回。')
        return
    stamp = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    bk = Path(os.environ['LOCALAPPDATA']) / 'WildsBetaTransfer' / 'Backups' / str(
        sid - 76561197960265728) / f'{stamp}_appearance'
    bk.mkdir(parents=True, exist_ok=True)
    (bk / a.beta.name).write_bytes(a.beta.read_bytes())
    tmp = a.beta.with_suffix('.tmp')
    tmp.write_bytes(raw)
    os.replace(tmp, a.beta)
    sc.unpack_save(a.beta.read_bytes(), sid)
    print(f'已写入 {a.beta}')
    print(f'写前备份 {bk}')


if __name__ == '__main__':
    main()
