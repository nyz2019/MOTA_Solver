"""Optional C99 hot-path kernel loader, builder, and pure-Python fallback."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sysconfig
from time import perf_counter


_DIFF_MAP = {"hard": 0, "normal": 1, "easy": 2}
_C_SOURCE = Path(__file__).with_name("_fast_kernel.c")


def _try_import_c():
    if os.environ.get("MOTA_DISABLE_C_KERNEL") in ("1", "true", "TRUE"):
        return None
    try:
        from . import _fast_kernel
        return _fast_kernel
    except ImportError:
        return None


_EXT = _try_import_c()
HAS_C_KERNEL = _EXT is not None


def battle_loss_py(enemy, attack, defense, eff_ward, diff_code=0):
    """Pure-Python reference battle_loss matching StaticTowerIR.battle_loss."""
    if len(enemy) >= 8:
        hp, enemy_attack, enemy_defense, _, first, magic, hits, solid_gap = enemy[:8]
        extra = enemy[9] if len(enemy) > 9 else None
    else:
        hp, enemy_attack, enemy_defense, _, first, magic, hits = enemy
        solid_gap = 0
        extra = None

    strike = attack - enemy_defense
    if strike <= 0:
        return None
    if solid_gap > 0 and strike > solid_gap:
        strike = solid_gap
    if diff_code == 2:
        strike = int(strike * 1.12)
        eff_ward = eff_ward + (eff_ward // 2)

    if isinstance(magic, bool):
        def_eff = 0 if magic else defense
    else:
        def_eff = defense - int(defense * float(magic))

    break_dmg = counter_flat = counter_atk = purge_dmg = 0
    counter_mode = 0
    if extra:
        break_armor, counter_ratio, counter_mode, purge_ratio = extra
        if break_armor:
            break_dmg = int(defense * break_armor)
        if counter_ratio and counter_mode == 2:
            counter_atk = int(attack * counter_ratio)
        elif counter_ratio and counter_mode in (1, 3):
            counter_flat = int(attack * counter_ratio)
        if purge_ratio and eff_ward > 0:
            purge_dmg = int(eff_ward * purge_ratio)

    retaliation = max(0, enemy_attack + counter_atk - def_eff)
    hero_turns = (hp - 1) // strike + 1
    hits_taken = hero_turns - 1 + first
    counter_turns = hero_turns if counter_mode == 3 else (hits_taken + 1)
    extra_dmg = break_dmg + purge_dmg + (counter_flat * counter_turns if counter_flat else 0)
    loss = max(0, hits_taken * hits * retaliation + extra_dmg - eff_ward)
    if diff_code == 1:
        loss = int(loss * 0.96)
    elif diff_code == 2:
        loss = int(loss * 0.90)
    return loss


def battle_loss_fast(enemy, attack, defense, eff_ward, difficulty="hard"):
    """Compute battle HP loss via C kernel when available, else pure Python."""
    diff_code = _DIFF_MAP.get(difficulty, 0)
    if _EXT is not None and isinstance(enemy, tuple):
        try:
            res = _EXT.battle_loss_tuple(enemy, attack, defense, eff_ward, diff_code)
            if res is not NotImplemented:
                return res
        except OverflowError:
            pass
    return battle_loss_py(enemy, attack, defense, eff_ward, diff_code)


def batch_battle_loss_fast(enemies, attack, defense, eff_ward, difficulty="hard"):
    """Compute battle HP losses for a sequence of enemy tuples."""
    diff_code = _DIFF_MAP.get(difficulty, 0)
    if _EXT is not None:
        try:
            res = _EXT.batch_battle_loss(enemies, attack, defense, eff_ward, diff_code)
            if not any(x is NotImplemented for x in res):
                return res
        except OverflowError:
            pass
    return [battle_loss_py(e, attack, defense, eff_ward, diff_code) for e in enemies]


def build_kernel(*, compiler=None) -> Path:
    """Compile mota/_fast_kernel.c in-place for the current Python interpreter."""
    global _EXT, HAS_C_KERNEL
    cc = compiler or shutil.which("gcc") or shutil.which("clang") or shutil.which("cc")
    if not cc:
        raise RuntimeError("No C compiler (gcc/clang/cc) found on PATH")
    include_dir = sysconfig.get_path("include")
    if not include_dir or not (Path(include_dir) / "Python.h").is_file():
        raise RuntimeError(f"Python.h not found in {include_dir!r}")
    ext_suffix = sysconfig.get_config_var("EXT_SUFFIX") or ".so"
    out_path = _C_SOURCE.with_name(f"_fast_kernel{ext_suffix}")
    cmd = [cc, "-O3", "-shared", "-fPIC", f"-I{include_dir}", str(_C_SOURCE), "-o", str(out_path)]
    subprocess.run(cmd, check=True)
    _EXT = _try_import_c()
    HAS_C_KERNEL = _EXT is not None
    return out_path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", action="store_true", help="Compile the optional C99 kernel")
    parser.add_argument("--bench", action="store_true", help="Benchmark C kernel vs pure Python")
    args = parser.parse_args(argv)

    if args.build:
        out = build_kernel()
        print(f"Built C kernel: {out} (loaded={HAS_C_KERNEL})")

    if args.bench or not args.build:
        enemies = tuple(
            (100 + i * 7, 25 + i, 8 + (i % 6), 5, i % 2, 0.5 if i % 5 == 0 else False, 1 + (i % 3), 1 if i % 7 == 0 else 0, 10,
             (0.9, 0.1, (i % 3) + 1, 2.0) if i % 4 == 0 else None)
            for i in range(64)
        )
        rounds = 2000
        t0 = perf_counter()
        for _ in range(rounds):
            [battle_loss_py(e, 24, 14, 20, 0) for e in enemies]
        t_py = perf_counter() - t0

        t0 = perf_counter()
        for _ in range(rounds):
            batch_battle_loss_fast(enemies, 24, 14, 20, "hard")
        t_c = perf_counter() - t0
        speedup = t_py / max(t_c, 1e-9)
        print(f"HAS_C_KERNEL={HAS_C_KERNEL} | py={t_py*1000:.2f}ms | fast={t_c*1000:.2f}ms | speedup={speedup:.2f}x")


if __name__ == "__main__":
    main()
