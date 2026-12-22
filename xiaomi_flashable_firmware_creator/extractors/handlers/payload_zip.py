from __future__ import annotations

import bz2
import hashlib
import lzma
import re
import shutil
import struct
import subprocess
from collections.abc import Callable, Sequence
from compression import zstd
from pathlib import Path
from zipfile import ZIP_STORED

from remotezip import RemoteFetcher, RemoteZip
from xiaomi_flashable_firmware_creator.extractors.handlers.base_handler import (
    BaseHandler,
)


class PayloadError(Exception):
    pass


# InstallOperation types (AOSP update_metadata.proto); any other type is a diff op
REPLACE, REPLACE_BZ, ZERO, DISCARD, REPLACE_XZ, ZSTD = 0, 1, 6, 7, 8, 14
UNPACK = {
    REPLACE: bytes,
    REPLACE_BZ: bz2.decompress,
    REPLACE_XZ: lzma.decompress,
    ZSTD: zstd.decompress,
}


def _varint(data: bytes, i: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = data[i]
        i += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if byte < 0x80:
            return value, i


def _fields(data: bytes):
    """(field number, value) pairs of a protobuf message: only the wire types the manifest uses."""
    i = 0
    while i < len(data):
        key, i = _varint(data, i)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(data, i)
        elif wire == 2:
            size, i = _varint(data, i)
            value, i = data[i : i + size], i + size
        elif wire == 1:
            value, i = data[i : i + 8], i + 8
        elif wire == 5:
            value, i = data[i : i + 4], i + 4
        else:
            raise PayloadError(f'unexpected protobuf wire type {wire} in payload manifest')
        yield number, value


def _ops(partition: list) -> list[dict]:
    """A PartitionUpdate's install operations (field 8), each with its dst_extents (field 6)."""
    return [
        dict(_fields(op)) | {6: [dict(_fields(e)) for n, e in _fields(op) if n == 6]}
        for n, op in partition
        if n == 8
    ]


class _RemotePayload:
    """A full payload.bin inside a remote zip, read with exact HTTP range requests."""

    def __init__(self, read: Callable[[int, int], bytes], blobs: int, block: int, partitions):
        self.read, self.blobs, self.block = read, blobs, block
        self.partitions: dict[str, tuple[int, bytes, list[dict]]] = partitions

    @classmethod
    def open(cls, read: Callable[[int, int], bytes], header_offset: int) -> _RemotePayload | None:
        """None when the payload can't be read this way (no CrAU header, an incremental)."""
        local = read(header_offset, 30)
        start = header_offset + 30 + sum(struct.unpack('<HH', local[26:30]))
        head = read(start, 24)
        if head[:4] != b'CrAU':
            return None
        version, manifest_size = struct.unpack('>QQ', head[4:20])
        signature_size, header = (
            (struct.unpack('>I', head[20:24])[0], 24) if version >= 2 else (0, 20)
        )
        manifest = read(start + header, manifest_size)
        block, partitions = 4096, {}
        for number, value in _fields(manifest):
            if number == 3:
                block = value
            elif number == 13:
                fields = list(_fields(value))
                ops = _ops(fields)
                if any(op.get(1, REPLACE) not in (*UNPACK, ZERO, DISCARD) for op in ops):
                    return None
                name = dict(fields).get(1, b'').decode(errors='replace')
                if not re.fullmatch(r'[A-Za-z0-9_-]+', name):  # it becomes a file path
                    raise PayloadError(f'Payload contains an invalid partition name: {name!r}')
                info = dict(_fields(dict(fields).get(7, b'')))
                if not info.get(1) or not info.get(2):  # no size or hash to check the image by
                    return None
                partitions[name] = (info[1], info[2], ops)
        # data_offset counts from the end of the manifest and its metadata signature
        return cls(read, start + header + manifest_size + signature_size, block, partitions)

    def write(self, name: str, path: Path):
        """Write one partition image to path and check it against the manifest's sha256."""
        size, digest, ops = self.partitions[name]
        data_ops = sorted(
            (op for op in ops if op.get(1, REPLACE) in UNPACK), key=lambda op: op.get(2, 0)
        )
        with path.open('wb') as image:
            i = 0
            while i < len(data_ops):
                # one range request per run of back-to-back blobs (a whole partition, usually)
                start = end = data_ops[i].get(2, 0)
                j = i
                while j < len(data_ops) and data_ops[j].get(2, 0) == end:
                    end += data_ops[j].get(3, 0)
                    j += 1
                window = self.read(self.blobs + start, end - start)
                for op in data_ops[i:j]:
                    at = op.get(2, 0) - start
                    data = UNPACK[op.get(1, REPLACE)](window[at : at + op.get(3, 0)])
                    for extent in op[6]:
                        length = extent.get(2, 0) * self.block
                        image.seek(extent.get(1, 0) * self.block)
                        image.write(data[:length])
                        data = data[length:]
                i = j
            image.truncate(size)  # ZERO/DISCARD ops and unwritten blocks read back as zeros
        with path.open('rb') as image:
            actual = hashlib.file_digest(image, 'sha256').digest()
        if digest and actual != digest:
            path.unlink()
            raise PayloadError(f'{name}.img sha256 mismatch: the payload data is corrupt')


class PayloadZip(BaseHandler):
    def __init__(self, zip_file_path, tmp_dir, extractor):
        super().__init__(zip_file_path, tmp_dir, extractor)
        self.files: list[str] = []
        self._payload_bin_path: Path | None = None
        self._partitions: set[str] = set()
        self._remote: _RemotePayload | None = None

    def prepare(self) -> list[str]:
        """Read the payload's partitions: a remote full payload over range requests, anything
        else by extracting payload.bin and listing it with payload-dumper-go."""

        self._remote = self._open_remote()
        if self._remote:
            self._partitions = set(self._remote.partitions)
            self.files = sorted(f'firmware-update/{name}.img' for name in self._partitions)
            return self.files

        payload_bin = self.extractor.extract('payload.bin', self._tmp_dir)
        self._payload_bin_path = Path(payload_bin)

        output = self._run_payload_dumper(['--list', str(self._payload_bin_path)])
        partitions = self._parse_partitions(output.stdout)
        if not partitions:
            raise PayloadError('payload-dumper-go did not return any partitions')

        self._partitions = partitions
        self.files = sorted(f'firmware-update/{name}.img' for name in partitions)
        return self.files

    def _open_remote(self) -> _RemotePayload | None:
        if not isinstance(self.extractor, RemoteZip):
            return None
        info = self.extractor.getinfo('payload.bin')
        if info.compress_type != ZIP_STORED:
            return None
        fetcher = RemoteFetcher(self.zip_file_path, timeout=(30, 300))
        return _RemotePayload.open(
            lambda at, size: fetcher.fetch((at, at + size - 1)).read(), info.header_offset
        )

    def extract(self, files_to_extract: list[str]):
        """Extract the requested partitions: over range requests for a remote full payload,
        else with payload-dumper-go."""

        if self._remote:
            out = Path(self._tmp_dir / 'firmware-update')
            out.mkdir(parents=True, exist_ok=True)
            for name in self._to_partition_names(set(self.files).intersection(files_to_extract)):
                self._remote.write(name, out / f'{name}.img')
            return

        if not self._payload_bin_path or not self._payload_bin_path.exists():
            raise PayloadError('payload.bin is missing; call prepare() first')

        requested_files = set(self.files).intersection(set(files_to_extract))
        if not requested_files:
            return

        partition_names = self._to_partition_names(requested_files)

        Path(self._tmp_dir / 'firmware-update').mkdir(parents=True, exist_ok=True)
        args = [
            '--output',
            str(Path(self._tmp_dir / 'firmware-update')),
            '--partitions',
            ','.join(sorted(partition_names)),
            str(self._payload_bin_path),
        ]

        self._run_payload_dumper(args)

        try:
            self._payload_bin_path.unlink()
        finally:  # pragma: no branch - defensive cleanup
            self._payload_bin_path = None

    def _to_partition_names(self, files: Sequence[str]) -> list[str]:
        names: list[str] = []
        for file in files:
            stem = Path(file).stem
            if stem:
                names.append(stem)
        if self._partitions:
            names = [name for name in names if name in self._partitions]
        return names

    @staticmethod
    def _parse_partitions(stdout: str) -> set[str]:
        partitions: set[str] = set()
        capturing = False
        for line in stdout.splitlines():
            if not capturing and line.strip().startswith('Found partitions:'):
                capturing = True
                continue
            if capturing:
                if '(' not in line:
                    break
                entries = [entry.strip() for entry in line.split(',') if entry.strip()]
                for entry in entries:
                    partitions.add(entry.split(' ')[0])
        if not partitions:
            # Fallback to regex in case output format changes slightly
            partitions.update(re.findall(r'\b([A-Za-z0-9_-]+)\s*\(', stdout))
        return partitions

    @staticmethod
    def _payload_dumper_path() -> str:
        binary = shutil.which('payload-dumper-go')
        if not binary:
            raise PayloadError('payload-dumper-go binary not found in PATH')
        return binary

    def _run_payload_dumper(self, args: list[str]) -> subprocess.CompletedProcess:
        binary = self._payload_dumper_path()
        try:
            return subprocess.run(
                [binary, *args],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as exc:  # pragma: no cover - defensive guard
            output = exc.stderr.strip() or exc.stdout.strip() or str(exc)
            raise PayloadError(f'payload-dumper-go failed: {output}') from exc
