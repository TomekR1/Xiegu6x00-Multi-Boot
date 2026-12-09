"""Read-only ext2/3/4 reader (extents, block maps, 64-bit descriptors, symlinks)."""
import struct

S_IFMT, S_IFDIR, S_IFREG, S_IFLNK = 0o170000, 0o040000, 0o100000, 0o120000


class Ext4:
    def __init__(self, f, offset=0):
        self.f, self.off = f, offset
        sb = self._raw(1024, 1024)
        assert struct.unpack_from("<H", sb, 56)[0] == 0xEF53, "not ext"
        self.block = 1024 << struct.unpack_from("<I", sb, 24)[0]
        self.first = struct.unpack_from("<I", sb, 20)[0]
        self.ipg = struct.unpack_from("<I", sb, 40)[0]
        rev = struct.unpack_from("<I", sb, 76)[0]
        self.isz = struct.unpack_from("<H", sb, 88)[0] if rev >= 1 else 128
        inc = struct.unpack_from("<I", sb, 96)[0]
        self.dsz = (struct.unpack_from("<H", sb, 254)[0] or 64) if inc & 0x80 else 32
        self.gdt = (self.first + 1) * self.block

    def _raw(self, pos, n):
        self.f.seek(self.off + pos)
        return self.f.read(n)

    def _blk(self, b, n=1):
        return self._raw(b * self.block, n * self.block)

    def _inode(self, ino):
        g, i = divmod(ino - 1, self.ipg)
        d = self._raw(self.gdt + g * self.dsz, self.dsz)
        t = struct.unpack_from("<I", d, 8)[0]
        if self.dsz >= 64:
            t |= struct.unpack_from("<I", d, 0x28)[0] << 32
        return self._raw(t * self.block + i * self.isz, min(self.isz, 256))

    def _ext(self, node):
        _m, n, _x, depth = struct.unpack_from("<HHHH", node, 0)
        for k in range(n):
            e = node[12 + 12 * k:24 + 12 * k]
            if depth == 0:
                lb, ln, hi, lo = struct.unpack("<IHHI", e)
                if ln <= 32768:
                    yield lb, (hi << 32) | lo, ln
            else:
                _l, lo, hi = struct.unpack_from("<IIH", e)
                yield from self._ext(self._blk((hi << 32) | lo))

    def _map(self, ib):
        ptrs = struct.unpack("<15I", ib)
        per = self.block // 4
        lb = [0]

        def walk(b, lvl):
            if lvl == 0:
                if b:
                    yield lb[0], b, 1
                lb[0] += 1
                return
            if not b:
                lb[0] += per ** lvl
                return
            for p in struct.unpack("<%dI" % per, self._blk(b)):
                yield from walk(p, lvl - 1)
        for p in ptrs[:12]:
            yield from walk(p, 0)
        for lvl, p in zip((1, 2, 3), ptrs[12:]):
            yield from walk(p, lvl)

    def data(self, inode):
        size = struct.unpack_from("<I", inode, 4)[0] | (struct.unpack_from("<I", inode, 108)[0] << 32)
        flags = struct.unpack_from("<I", inode, 32)[0]
        mode = struct.unpack_from("<H", inode, 0)[0]
        if (flags & 0x10000000) or ((mode & S_IFMT) == S_IFLNK and size < 60 and not flags & 0x80000):
            return bytes(inode[40:100][:size])
        runs = self._ext(inode[40:100]) if flags & 0x80000 else self._map(inode[40:100])
        out = bytearray(size)
        for lb, pb, n in runs:
            s = lb * self.block
            if s >= size:
                continue
            n = min(n, (size - s + self.block - 1) // self.block)
            c = self._blk(pb, n)
            out[s:s + len(c)] = c[:size - s]
        return bytes(out)

    def _entries(self, inode):
        d, pos = self.data(inode), 0
        while pos + 8 <= len(d):
            ino, rec, nl = struct.unpack_from("<IHB", d, pos)
            if rec < 8:
                break
            if ino:
                yield d[pos + 8:pos + 8 + nl].decode("utf-8", "replace"), ino
            pos += rec

    def resolve(self, path, follow=True, depth=0):
        parts = [p for p in path.split("/") if p and p != "."]
        inode, done = self._inode(2), []
        for i, p in enumerate(parts):
            if p == "..":
                done = done[:-1]
                inode = self.resolve("/" + "/".join(done), True, depth + 1)
                continue
            nxt = dict(self._entries(inode)).get(p)
            if nxt is None:
                return None
            inode = self._inode(nxt)
            mode = struct.unpack_from("<H", inode, 0)[0] & S_IFMT
            if mode == S_IFLNK and (follow or i < len(parts) - 1) and depth < 16:
                t = self.data(inode).decode()
                base = "" if t.startswith("/") else "/" + "/".join(done)
                rest = "/".join(parts[i + 1:])
                return self.resolve(base + "/" + t + ("/" + rest if rest else ""), follow, depth + 1)
            done.append(p)
        return inode

    def read(self, path):
        i = self.resolve(path)
        if i is None or (struct.unpack_from("<H", i, 0)[0] & S_IFMT) != S_IFREG:
            return None
        return self.data(i)

    def listdir(self, path):
        i = self.resolve(path)
        if i is None or (struct.unpack_from("<H", i, 0)[0] & S_IFMT) != S_IFDIR:
            return []
        return sorted(n for n, _ in self._entries(i) if n not in (".", ".."))
