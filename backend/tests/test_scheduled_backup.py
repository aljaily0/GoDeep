import hashlib
from pathlib import Path

def test_backup_checksum_streaming_matches_standard_digest(tmp_path):
    target = tmp_path / "backup.dump"
    target.write_bytes(b"postgres-backup-test")
    digest = hashlib.sha256()
    with target.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4), b""):
            digest.update(chunk)
    assert digest.hexdigest() == hashlib.sha256(target.read_bytes()).hexdigest()
