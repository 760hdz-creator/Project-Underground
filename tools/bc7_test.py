"""Checks the BC7 code of runtime/src/hdtex.c against Pillow's BC7 decoder.

1. hdtex_bc7_block: random 16-byte blocks (every mode, partition and rotation) must decode to Pillow's texels.
2. hdtex_bc7_alpha2: after the in-place patch a block must decode to the old colour and to min(alpha * 2, 255),
   within the step that the block's alpha bits (and its fixed p-bit) allow.
3. add_file: a DX10-header .dds with mips gets data offset 148 and the thumbnail of its 16-px mip.

usage: python tools/bc7_test.py        (needs Pillow and numpy; builds a small test exe in out/bc7_test)
"""
import os
import struct
import subprocess
import sys

import numpy as np
from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import bootstrap  # noqa: E402

HARNESS = r"""
#include "hdtex.c"
static uint8_t *slurp(const char *p, long *n) {
    FILE *f = fopen(p, "rb");
    fseek(f, 0, SEEK_END); *n = ftell(f); fseek(f, 0, SEEK_SET);
    uint8_t *b = malloc((size_t)*n);
    if (fread(b, 1, (size_t)*n, f) != (size_t)*n) exit(2);
    fclose(f);
    return b;
}
int main(int argc, char **argv) {
    if (argc < 3) return 2;
    if (!strcmp(argv[1], "add")) {   /* index one file: header fields, then the thumbnail as hex */
        add_file(argv[2]);
        if (!npacks) { printf("rejected\n"); return 0; }
        printf("%d %d %d %d %08x %d %d\n", packs[0].w, packs[0].h, packs[0].levels, packs[0].off, packs[0].fourcc,
               packs[0].tw, packs[0].th);
        for (int i = 0; i < packs[0].tw * packs[0].th * 3; i++) printf("%02x", packs[0].thumb[i]);
        printf("\n");
        return 0;
    }
    long n;
    uint8_t *b = slurp(argv[2], &n);
    FILE *o = fopen(argv[3], "wb");
    for (long k = 0; k + 16 <= n; k += 16) {
        if (!strcmp(argv[1], "dec")) {   /* blocks -> 16 RGBA texels each */
            uint32_t px[16];
            hdtex_bc7_block(b + k, px);
            fwrite(px, 4, 16, o);
        } else {                         /* blocks -> blocks with alpha x 2 */
            hdtex_bc7_alpha2(b + k);
            fwrite(b + k, 1, 16, o);
        }
    }
    fclose(o);
    return 0;
}
"""


def dds_dx10(w, h, levels, data, dxgi=98):
    """A .dds with the DX10 header extension: `levels` mip levels of block data, back to back."""
    pf = struct.pack("<II4s5I", 32, 4, b"DX10", 0, 0, 0, 0, 0)
    hd = struct.pack("<4s7I44s", b"DDS ", 124, 0x1007 | 0x20000 | 0x80000, h, w, len(data), 0, levels, b"\0" * 44)
    hd += pf + struct.pack("<5I", 0x401008, 0, 0, 0, 0)
    assert len(hd) == 128
    return hd + struct.pack("<5I", dxgi, 3, 0, 1, 0) + data


def pillow_rgba(blocks, bw, bh, tmp):
    """Pillow's decode of bw x bh blocks -> per block 16 RGBA texels (uint8 [n, 16, 4])."""
    path = os.path.join(tmp, "ref.dds")
    with open(path, "wb") as f:
        f.write(dds_dx10(bw * 4, bh * 4, 1, blocks))
    im = np.asarray(Image.open(path).convert("RGBA"))
    return im.reshape(bh, 4, bw, 4, 4).transpose(0, 2, 1, 3, 4).reshape(bh * bw, 16, 4)


def half_clamped(block):
    """True when the block's alpha endpoints lie on both sides of 128 (only some of them clamp at 255 when doubled)."""
    v = int.from_bytes(block, "little")
    mode = (v & -v).bit_length() - 1

    def get(pos, n):
        return v >> pos & ((1 << n) - 1)

    def expand(x, bits):
        return (x << (8 - bits) | x >> (2 * bits - 8)) & 255

    if mode == 4 or mode == 5:
        rot, cb = get(mode + 1, 2), 5 if mode == 4 else 7
        n = cb if rot else (6 if mode == 4 else 8)
        pos = 8 + (rot - 1 if rot else 3) * 2 * cb
        ep = [expand(get(pos + k * n, n), n) for k in range(2)]
    elif mode == 6:
        ep = [expand(get(49 + k * 7, 7) << 1 | get(63 + k, 1), 8) for k in range(2)]
    elif mode == 7:
        ep = [expand(get(74 + k * 5, 5) << 1 | get(94 + k, 1), 6) for k in range(4)]
    else:
        return False
    return min(ep) < 128 <= max(ep)


def main():
    tmp = os.path.join(ROOT, "out", "bc7_test")
    os.makedirs(tmp, exist_ok=True)
    src, exe = os.path.join(tmp, "harness.c"), os.path.join(tmp, "bc7_test.exe")
    with open(src, "w") as f:
        f.write(HARNESS)
    cc = os.path.join(bootstrap.llvm_mingw_dir(), "bin", "clang.exe" if os.name == "nt" else "clang")
    subprocess.check_call([cc, "-O2", "-Wall", "-Wno-unused-function", "-D_CRT_SECURE_NO_WARNINGS",
                           "-I" + os.path.join(ROOT, "runtime", "src"), src, "-o", exe])

    def run(mode, data):
        a, b = os.path.join(tmp, "in.bin"), os.path.join(tmp, "out.bin")
        with open(a, "wb") as f:
            f.write(data)
        subprocess.check_call([exe, mode, a, b])
        with open(b, "rb") as f:
            return f.read()

    rng = np.random.default_rng(7)
    bw, bh = 256, 256
    raw = rng.integers(0, 256, (bw * bh, 16), dtype=np.uint8)
    # random bytes give mode 7 only once in 256 blocks: force the mode bits so that every mode gets 1/8 of the blocks
    mode = np.arange(bw * bh) % 8
    raw[:, 0] = (raw[:, 0] & ~((2 << mode) - 1) | (1 << mode)).astype(np.uint8)
    blocks = raw.tobytes()

    ours = np.frombuffer(run("dec", blocks), np.uint8).reshape(-1, 16, 4)
    ref = pillow_rgba(blocks, bw, bh, tmp)
    bad = np.flatnonzero((ours != ref).any(axis=(1, 2)))
    for m in range(8):
        print(f"decode mode {m}: {np.count_nonzero(mode == m)} blocks, {np.count_nonzero(mode[bad] == m)} differ")
    fail = len(bad) > 0

    # alpha x 2: colour unchanged, alpha close to min(2a, 255). The reference decode is Pillow's on both sides.
    patched = run("a2", blocks)
    after = pillow_rgba(patched, bw, bh, tmp).astype(int)
    before = ref.astype(int)
    want = np.minimum(before[..., 3] * 2, 255)
    # a rotation (modes 4, 5) moves alpha into a colour slot of the block; the decoded colour must still not move
    col = np.abs(after[..., :3] - before[..., :3]).max(axis=(1, 2))
    err = np.abs(after[..., 3] - want).max(axis=1)
    # the texels between two endpoints of which only one was clamped at 255 cannot be exact: count them apart
    clamped = np.array([half_clamped(raw[i].tobytes()) for i in range(len(raw))])
    for m in range(8):
        s = mode == m
        print(f"alpha x2 mode {m}: colour moved {col[s].max()}, alpha error max {err[s & ~clamped].max()} "
              f"(mean {err[s & ~clamped].mean():.2f}); half-clamped blocks {np.count_nonzero(s & clamped)}: "
              f"max {err[s & clamped].max() if (s & clamped).any() else 0}")
    # steps: mode 4 alpha 6 bits (or 5 rotated), mode 5 exact (7 bits rotated), mode 6 p-bit fixed, mode 7 5 bits + p
    limit = {0: 0, 1: 0, 2: 0, 3: 0, 4: 8, 5: 2, 6: 2, 7: 8}
    for m in range(8):
        s = (mode == m) & ~clamped
        if col[mode == m].max() or err[s].max() > limit[m]:
            fail = True

    # a file as a pack has them: 64x32 with 5 levels (64x32 .. 4x2 blocks rounded up), thumbnail from the 16x8 level
    levels, lv = [], []
    for l in range(5):
        lw, lh = max(64 >> l, 1), max(32 >> l, 1)
        n = ((lw + 3) // 4) * ((lh + 3) // 4)
        d = rng.integers(0, 256, (n, 16), dtype=np.uint8)
        d[:, 0] = (d[:, 0] & 0x80) | 0x40   # mode 6
        levels.append(d.tobytes())
        lv.append((lw, lh))
    path = os.path.join(tmp, "0123456789abcdef-00001993.dds")
    with open(path, "wb") as f:
        f.write(dds_dx10(64, 32, 5, b"".join(levels)))
    out = subprocess.check_output([exe, "add", path, "-"], text=True).split("\n")
    print("add_file:", out[0])
    t = pillow_rgba(levels[2], 4, 2, tmp).reshape(2, 4, 4, 4, 4).transpose(0, 2, 1, 3, 4).reshape(8, 16, 4)[..., :3]
    if out[0] != "64 32 5 148 20374342 16 8" or bytes.fromhex(out[1]) != t.astype(np.uint8).tobytes():
        print("add_file: wrong header fields or thumbnail")
        fail = True
    print("FAIL" if fail else "PASS")
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
