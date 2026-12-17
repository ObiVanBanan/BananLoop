#!/usr/bin/env python3
"""Convert a single-platform OCI image archive to a Docker load archive.

This lets the local public DEV runner inspect and execute the exact OCI output
from BuildKit's timestamp-rewriting exporter. It verifies every OCI layer's
uncompressed diff ID before producing the archive.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import tarfile
import tempfile
from pathlib import Path


def _read_blob(archive: tarfile.TarFile, digest: str) -> bytes:
    algorithm, hexdigest = digest.split(":", 1)
    if algorithm != "sha256" or len(hexdigest) != 64:
        raise ValueError("only SHA-256 OCI descriptors are supported")
    raw = archive.extractfile(f"blobs/sha256/{hexdigest}").read()  # type: ignore[union-attr]
    if hashlib.sha256(raw).hexdigest() != hexdigest:
        raise ValueError(f"OCI blob digest mismatch: {digest}")
    return raw


def convert(source: Path, destination: Path, tag: str) -> None:
    if not tag or any(c.isspace() for c in tag):
        raise ValueError("image tag must be a nonempty string without whitespace")
    with tarfile.open(source, "r:*") as archive:
        index = json.load(archive.extractfile("index.json"))
        descriptors = index.get("manifests", [])
        if len(descriptors) != 1:
            raise ValueError("OCI archive must contain exactly one platform manifest")
        descriptor = descriptors[0]
        if descriptor.get("platform") != {"architecture": "amd64", "os": "linux"}:
            raise ValueError("OCI archive must target linux/amd64")
        manifest_raw = _read_blob(archive, descriptor["digest"])
        manifest = json.loads(manifest_raw)
        config_raw = _read_blob(archive, manifest["config"]["digest"])
        config = json.loads(config_raw)
        layers = manifest.get("layers", [])
        diff_ids = config.get("rootfs", {}).get("diff_ids", [])
        if len(layers) != len(diff_ids):
            raise ValueError("OCI layer count does not match config diff ID count")

        config_path = manifest["config"]["digest"].split(":", 1)[1] + ".json"
        with tempfile.TemporaryDirectory(prefix="bl044-oci-layers-") as temporary:
            extracted: list[Path] = []
            for index, (layer, expected_diff_id) in enumerate(zip(layers, diff_ids)):
                blob = io.BytesIO(_read_blob(archive, layer["digest"]))
                layer_path = Path(temporary) / str(index) / "layer.tar"
                layer_path.parent.mkdir()
                digest = hashlib.sha256()
                with gzip.GzipFile(fileobj=blob, mode="rb") as compressed:
                    with layer_path.open("wb") as output:
                        while chunk := compressed.read(1024 * 1024):
                            digest.update(chunk)
                            output.write(chunk)
                if f"sha256:{digest.hexdigest()}" != expected_diff_id:
                    raise ValueError(f"uncompressed layer {index} diff ID mismatch")
                extracted.append(layer_path)

            manifest_json = json.dumps([{
                "Config": config_path,
                "RepoTags": [tag],
                "Layers": [f"layers/{i}/layer.tar" for i in range(len(extracted))],
            }], separators=(",", ":")).encode()
            destination.parent.mkdir(parents=True, exist_ok=True)
            with tarfile.open(destination, "w") as docker_archive:
                for name, raw in (("manifest.json", manifest_json), (config_path, config_raw)):
                    info = tarfile.TarInfo(name)
                    info.size = len(raw)
                    docker_archive.addfile(info, io.BytesIO(raw))
                for index, layer_path in enumerate(extracted):
                    info = tarfile.TarInfo(f"layers/{index}/layer.tar")
                    info.size = layer_path.stat().st_size
                    with layer_path.open("rb") as stream:
                        docker_archive.addfile(info, stream)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--tag", required=True)
    args = parser.parse_args()
    convert(args.input, args.output, args.tag)
    print(json.dumps({"archive": str(args.output.resolve()), "tag": args.tag}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
