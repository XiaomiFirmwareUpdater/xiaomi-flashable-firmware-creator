"""Remote payload.bin extraction over range requests, against a hand-built full payload."""

import hashlib
import io
import lzma
import struct
import subprocess
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

import pytest

from xiaomi_flashable_firmware_creator.extractors.handlers import payload_zip
from xiaomi_flashable_firmware_creator.extractors.handlers.payload_zip import (
    PayloadError,
    PayloadZip,
)

BLOCK = 4096


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        out.append(n & 0x7F | (0x80 if n > 0x7F else 0))
        n >>= 7
        if not n:
            return bytes(out)


def _field(number: int, value: int | bytes) -> bytes:
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    return _varint(number << 3 | 2) + _varint(len(value)) + value


def _op(kind: int, offset: int, blob: bytes, extents: list[tuple[int, int]]) -> bytes:
    body = _field(1, kind) + _field(2, offset) + _field(3, len(blob))
    return body + b''.join(_field(6, _field(1, s) + _field(2, n)) for s, n in extents)


def _payload(
    diff_op: bool = False, bad_hash: bool = False, no_hash: bool = False, name: bytes = b'modem'
) -> tuple[bytes, dict[str, bytes]]:
    """A CrAU v2 payload with two partitions: modem (REPLACE, XZ, ZERO and an unwritten tail
    block) and system (REPLACE). Returns the payload and the expected images."""
    a, b = b'A' * BLOCK, b'B' * 2 * BLOCK
    xz_b = lzma.compress(b)
    modem = a + b + bytes(BLOCK) + bytes(BLOCK)  # blocks 0, 1-2, 3 (ZERO), 4 (unwritten)
    system = b'S' * BLOCK
    blobs = a + xz_b + system
    modem_ops = [
        _op(0, 0, a, [(0, 1)]),
        _op(8, len(a), xz_b, [(1, 2)]),
        _field(1, 6) + _field(6, _field(1, 3) + _field(2, 1)),
    ]
    if diff_op:
        modem_ops.append(_field(1, 9) + _field(6, _field(1, 0) + _field(2, 1)))  # BROTLI_BSDIFF
    digest = hashlib.sha256(b'wrong' if bad_hash else modem).digest()
    partitions = [
        _field(1, name)
        + _field(7, _field(1, len(modem)) + (b'' if no_hash else _field(2, digest)))
        + b''.join(_field(8, op) for op in modem_ops),
        _field(1, b'system')
        + _field(7, _field(1, len(system)) + _field(2, hashlib.sha256(system).digest()))
        + _field(8, _op(0, len(a) + len(xz_b), system, [(0, 1)])),
    ]
    manifest = _field(3, BLOCK) + b''.join(_field(13, p) for p in partitions)
    signature = b'sig!'
    header = b'CrAU' + struct.pack('>QQI', 2, len(manifest), len(signature))
    return header + manifest + signature + blobs, {'modem': modem, 'system': system}


def _remote_handler(
    monkeypatch, tmp_path: Path, payload: bytes, compression=ZIP_STORED
) -> tuple[PayloadZip, list]:
    """A PayloadZip whose 'remote' zip is a local file; records each range it fetches."""
    rom = tmp_path / 'rom.zip'
    with ZipFile(rom, 'w') as archive:
        archive.writestr('META-INF/com/android/metadata', 'ota-type=AB\n')
        archive.writestr('payload.bin', payload, compress_type=compression)
    data, ranges = rom.read_bytes(), []

    class FakeFetcher:
        def __init__(self, url, **kwargs):
            assert url == 'https://example.com/rom.zip'

        def fetch(self, data_range, stream=False):
            ranges.append(data_range)
            return io.BytesIO(data[data_range[0] : data_range[1] + 1])

    monkeypatch.setattr(payload_zip, 'RemoteZip', ZipFile)
    monkeypatch.setattr(payload_zip, 'RemoteFetcher', FakeFetcher)
    out = tmp_path / 'out'
    return PayloadZip('https://example.com/rom.zip', out, ZipFile(rom)), ranges


def test_remote_payload_extracts_only_wanted_partitions(monkeypatch, tmp_path: Path) -> None:
    payload, images = _payload()
    handler, ranges = _remote_handler(monkeypatch, tmp_path, payload)
    assert handler.prepare() == ['firmware-update/modem.img', 'firmware-update/system.img']
    handler.extract(['firmware-update/modem.img'])

    out = tmp_path / 'out' / 'firmware-update'
    assert (out / 'modem.img').read_bytes() == images['modem']
    assert not (out / 'system.img').exists()
    assert len(ranges) == 4  # local header, CrAU header, manifest, modem's blobs in one range
    assert sum(end - start + 1 for start, end in ranges) < len(payload)


def test_remote_payload_sha_mismatch_raises(monkeypatch, tmp_path: Path) -> None:
    handler, _ = _remote_handler(monkeypatch, tmp_path, _payload(bad_hash=True)[0])
    handler.prepare()
    with pytest.raises(PayloadError, match='sha256 mismatch'):
        handler.extract(['firmware-update/modem.img'])
    assert not (tmp_path / 'out' / 'firmware-update' / 'modem.img').exists()


def test_remote_payload_rejects_path_in_partition_name(monkeypatch, tmp_path: Path) -> None:
    handler, _ = _remote_handler(monkeypatch, tmp_path, _payload(name=b'../../evil')[0])
    with pytest.raises(PayloadError, match='invalid partition name'):
        handler.prepare()


@pytest.mark.parametrize(
    ('payload', 'compression'),
    [
        (_payload(diff_op=True)[0], ZIP_STORED),
        (_payload(no_hash=True)[0], ZIP_STORED),
        (_payload()[0], ZIP_DEFLATED),
    ],
    ids=['diff-op', 'no-hash', 'deflated'],
)
def test_remote_payload_falls_back_to_payload_dumper(
    monkeypatch, tmp_path: Path, payload: bytes, compression: int
) -> None:
    handler, _ = _remote_handler(monkeypatch, tmp_path, payload, compression)
    calls = []

    def fake_dumper(self, args):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, 'Found partitions:\nmodem (20 kB)\n', '')

    monkeypatch.setattr(PayloadZip, '_run_payload_dumper', fake_dumper)
    assert handler.prepare() == ['firmware-update/modem.img']
    assert calls[0][0] == '--list'
