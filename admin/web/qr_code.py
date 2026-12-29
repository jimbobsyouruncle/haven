"""A small QR code encoder for the console (#632): byte mode, error correction M, versions 1 to 20.

Standard library only, and nothing leaves this process. The algorithm and tables are those of
ISO/IEC 18004; test_haven_admin_web.py holds matrices made by an independent encoder.
"""

MAX_VERSION = 20
# Level M, versions 1 to 20: error correction bytes in each block, and the number of blocks.
ECC_BYTES = (10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26)
BLOCKS = (1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16)
MASKS = (
    lambda x, y: (x + y) % 2, lambda x, y: y % 2, lambda x, y: x % 3, lambda x, y: (x + y) % 3,
    lambda x, y: (x // 3 + y // 2) % 2, lambda x, y: x * y % 2 + x * y % 3,
    lambda x, y: (x * y % 2 + x * y % 3) % 2, lambda x, y: ((x + y) % 2 + x * y % 3) % 2,
)


def _multiply(a, b):
    """Product in GF(256) with the QR polynomial."""
    product = 0
    for bit in range(7, -1, -1):
        product = ((product << 1) ^ ((product >> 7) * 0x11D)) ^ (((b >> bit) & 1) * a)
    return product


def _remainder(data, degree):
    """The Reed-Solomon error correction bytes of one block."""
    divisor, root = [0] * (degree - 1) + [1], 1
    for _ in range(degree):
        for index in range(degree):
            divisor[index] = _multiply(divisor[index], root) ^ (divisor[index + 1] if index + 1 < degree else 0)
        root = _multiply(root, 2)
    result = [0] * degree
    for byte in data:
        factor = byte ^ result.pop(0)
        result.append(0)
        for index, value in enumerate(divisor):
            result[index] ^= _multiply(value, factor)
    return result


def _raw_bytes(version):
    modules = (16 * version + 128) * version + 64
    if version >= 2:
        count = version // 7 + 2
        modules -= (25 * count - 10) * count - 55
        if version >= 7:
            modules -= 36
    return modules // 8


def _capacity(version):
    return _raw_bytes(version) - ECC_BYTES[version - 1] * BLOCKS[version - 1]


def _codewords(data, version):
    """Data with its header and padding, split into blocks, with error correction, interleaved."""
    room = _capacity(version)
    bits = "0100" + format(len(data), "08b" if version < 10 else "016b") + "".join(format(b, "08b") for b in data)
    bits += "0" * min(4, room * 8 - len(bits))
    bits += "0" * (-len(bits) % 8)
    stream = [int(bits[i:i + 8], 2) for i in range(0, len(bits), 8)]
    stream += [(0xEC, 0x11)[i % 2] for i in range(room - len(stream))]
    count, degree = BLOCKS[version - 1], ECC_BYTES[version - 1]
    short, longer = divmod(room, count)
    blocks, start = [], 0
    for index in range(count):
        size = short + (index >= count - longer)
        blocks.append(stream[start:start + size])
        start += size
    checks = [_remainder(block, degree) for block in blocks]
    out = [block[i] for i in range(short + 1) for block in blocks if i < len(block)]
    return out + [check[i] for i in range(degree) for check in checks]


def _alignment(version):
    if version == 1:
        return []
    count, size = version // 7 + 2, version * 4 + 17
    step = (version * 8 + count * 3 + 5) // (count * 4 - 4) * 2
    return [6] + sorted(size - 7 - i * step for i in range(count - 1))


def matrix(text, mask=None):
    """The modules of `text` as rows of booleans (True is dark), without the quiet zone."""
    data = text.encode("utf-8")
    for version in range(1, MAX_VERSION + 1):
        if 4 + (8 if version < 10 else 16) + 8 * len(data) <= _capacity(version) * 8:
            break
    else:
        raise ValueError("too long for a QR code")
    size = version * 4 + 17
    grid = [[False] * size for _ in range(size)]
    fixed = [[False] * size for _ in range(size)]

    def put(x, y, dark):
        grid[y][x], fixed[y][x] = bool(dark), True

    for i in range(size):
        put(6, i, i % 2 == 0)
        put(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (size - 4, 3), (3, size - 4)):      # finder patterns and their separators
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                if 0 <= cx + dx < size and 0 <= cy + dy < size:
                    put(cx + dx, cy + dy, max(abs(dx), abs(dy)) not in (2, 4))
    places = _alignment(version)
    for i, cx in enumerate(places):
        for j, cy in enumerate(places):
            if (i, j) not in ((0, 0), (0, len(places) - 1), (len(places) - 1, 0)):
                for dy in range(-2, 3):
                    for dx in range(-2, 3):
                        put(cx + dx, cy + dy, max(abs(dx), abs(dy)) != 1)
    if version >= 7:
        rest = version
        for _ in range(12):
            rest = (rest << 1) ^ ((rest >> 11) * 0x1F25)
        bits = version << 12 | rest
        for i in range(18):
            a, b = size - 11 + i % 3, i // 3
            put(a, b, bits >> i & 1)
            put(b, a, bits >> i & 1)

    def format_bits(chosen):
        value = chosen      # level M is 00, so the five format bits are the mask alone
        rest = value
        for _ in range(10):
            rest = (rest << 1) ^ ((rest >> 9) * 0x537)
        bits = (value << 10 | rest) ^ 0x5412
        first = [(8, i) for i in range(6)] + [(8, 7), (8, 8), (7, 8)] + [(14 - i, 8) for i in range(9, 15)]
        second = [(size - 1 - i, 8) for i in range(8)] + [(8, size - 15 + i) for i in range(8, 15)]
        for i in range(15):
            put(*first[i], bits >> i & 1)
            put(*second[i], bits >> i & 1)
        put(8, size - 8, True)

    format_bits(0)      # reserves its modules before the data is placed
    words = _codewords(data, version)
    index = 0
    for right in range(size - 1, 0, -2):      # two columns at a time, up and down in turn
        right -= right <= 6
        for step in range(size):
            y = size - 1 - step if (right + 1) & 2 == 0 else step
            for x in (right, right - 1):
                if not fixed[y][x] and index < len(words) * 8:
                    grid[y][x] = bool(words[index >> 3] >> (7 - index % 8) & 1)
                    index += 1

    def masked(chosen):
        format_bits(chosen)
        return [[dark ^ (not fixed[y][x] and MASKS[chosen](x, y) == 0) for x, dark in enumerate(row)]
                for y, row in enumerate(grid)]

    def penalty(rows):
        score = 0
        for line in ["".join("1" if d else "0" for d in row) for row in [*rows, *zip(*rows)]]:
            run = 1
            for previous, dark in zip(line, line[1:] + " "):
                if dark == previous:
                    run += 1
                    continue
                score += run - 2 if run >= 5 else 0
                run = 1
            padded = "0000" + line + "0000"      # the quiet zone is light
            score += 40 * sum(padded.startswith(p, i) for p in ("00001011101", "10111010000")
                              for i in range(len(padded)))
        score += 3 * sum(rows[y][x] == rows[y][x + 1] == rows[y + 1][x] == rows[y + 1][x + 1]
                         for y in range(size - 1) for x in range(size - 1))
        dark = sum(map(sum, rows))
        return score + 10 * ((abs(dark * 20 - size * size * 10) + size * size - 1) // (size * size) - 1)

    return masked(mask) if mask is not None else min((masked(m) for m in range(8)), key=penalty)


def svg(text, label):
    """An inline SVG: dark on white in both themes, with a four-module quiet zone.

    `label` is the text alternative. Attributes only: the console's CSP allows no inline style.
    """
    rows = matrix(text)
    side = len(rows) + 8
    path = "".join(f"M{x + 4} {y + 4}h1v1h-1z" for y, row in enumerate(rows) for x, dark in enumerate(row) if dark)
    return (f'<svg class="qr" role="img" aria-label="{label}" viewBox="0 0 {side} {side}" width="264" height="264" '
            f'shape-rendering="crispEdges"><rect width="{side}" height="{side}" fill="#fff"/>'
            f'<path fill="#000" d="{path}"/></svg>')
