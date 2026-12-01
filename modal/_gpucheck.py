"""GPU が確保できるかだけを確かめる最小のアプリ（切り分け用）。

ReceiptFlow の本体とは無関係。`modal run modal\_gpucheck.py` で
L4 が割り当てられるか、nvidia-smi が動くかだけを見る。
本体が Pending のまま動かないとき、原因が「GPU の空き待ち」なのか
「こちらのコード/イメージ」なのかを切り分けるために使う。
"""

import modal

app = modal.App("receiptflow-gpucheck")

# pip install を一切しない（イメージ準備で止まる要素を排除する）
image = modal.Image.debian_slim()


@app.function(image=image, gpu="L4", timeout=120)
def check() -> str:
    import subprocess

    out = subprocess.run(
        ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
        capture_output=True,
        text=True,
    )
    print("[gpu] " + (out.stdout or out.stderr or "(no output)"))
    return "ok"


@app.local_entrypoint()
def main() -> None:
    print("[result] " + check.remote())
