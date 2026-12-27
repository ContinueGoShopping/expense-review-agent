"""隔离的本地材料修改演示，不连接模型或持久演示库。"""
from pathlib import Path
from tempfile import TemporaryDirectory

from app.database import initialize
from app.materials import update_claim
from app.reviews import preview


def main():
    with TemporaryDirectory() as folder:
        path = Path(folder) / "materials.sqlite3"
        initialize(path)
        before = preview(path, "U1", "B001")
        for expected, cents in [(1, 12501), (1, 12502), (2, 12500)]:
            print(update_claim(path, "U1", "B001", "BX101", expected, {"amount_cents": cents}))
        after = preview(path, "U1", "B001")
        print("金额已恢复，原快照仍有效：", before["snapshot_hash"] == after["snapshot_hash"])


if __name__ == "__main__":
    main()
