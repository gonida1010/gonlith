# KURE-v2를 가중치 없는 int8 ONNX 그래프와 가중치 변환 규칙(recipe.json)으로 내보내는 개발자용 스크립트 (torch·pylate·onnx 필요, docs/design.md §9)
import argparse
import hashlib
import json
import sys
import tempfile
import tomllib
from pathlib import Path

import numpy as np
import onnx
import torch
from onnx import TensorProto, numpy_helper
from onnxruntime.quantization import QuantType, quantize_dynamic
from pylate import models

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from gonlith.semantic import build_weights, read_tensors  # noqa: E402

RUNTIME_FILES = ("tokenizer.json", "config_sentence_transformers.json")
INLINE_BYTES = 1024
ALIGNMENT = 4096


class TokenEncoder(torch.nn.Module):
    def __init__(self, model):
        super().__init__()
        self.encoder = model[0].auto_model
        self.heads = torch.nn.ModuleList(list(model)[1:])

    def forward(self, input_ids, attention_mask):
        hidden = self.encoder(input_ids=input_ids, attention_mask=attention_mask).last_hidden_state
        for head in self.heads:
            hidden = head({"token_embeddings": hidden})["token_embeddings"]
        return torch.nn.functional.normalize(hidden, dim=-1)


def export_int8(source, folder):
    model = models.ColBERT(str(source), device="cpu", model_kwargs={"attn_implementation": "eager", "dtype": torch.float32})
    encoder = TokenEncoder(model.eval()).eval()
    ids = torch.randint(5, model.tokenizer.vocab_size, (2, 150), generator=torch.Generator().manual_seed(42))
    mask = torch.ones_like(ids)
    mask[0, 100:] = 0
    axes = {0: torch.export.Dim("batch"), 1: torch.export.Dim("tokens")}
    torch.onnx.export(
        encoder,
        (ids, mask),
        str(folder / "float.onnx"),
        dynamo=True,
        input_names=["input_ids", "attention_mask"],
        output_names=["token_embeddings"],
        dynamic_shapes={"input_ids": axes, "attention_mask": axes},
        external_data=True,
    )
    quantize_dynamic(
        str(folder / "float.onnx"),
        str(folder / "int8.onnx"),
        weight_type=QuantType.QInt8,
        per_channel=True,
        op_types_to_quantize=["MatMul", "Gemm", "Gather"],
    )
    return onnx.load(str(folder / "int8.onnx"))


def locate(tensors, shape, matches):
    for transpose in (False, True):
        for (file, name), values in tensors.items():
            candidate = values.T if transpose else values
            if candidate.shape == shape and matches(candidate):
                return {"file": file, "tensor": name, "transpose": transpose}
    return None


def quantized_rule(tensors, values, scale, zero_point):
    if values.dtype == np.uint8:
        found = locate(tensors, values.shape, lambda w: np.abs((values.astype(np.float32) - zero_point) * scale - w).max() <= scale * 1.01)
        return dict(found, kind="uint8", scale=float(scale), zero_point=int(zero_point))
    if np.any(zero_point):
        raise ValueError("expected symmetric int8 weights")
    axis = values.shape.index(scale.size) if values.shape[0] != values.shape[1] else None
    for reduce_axis in (0, 1) if axis is None else (1 - axis,):
        found = locate(tensors, values.shape, lambda w: np.allclose(np.abs(w).max(axis=reduce_axis) / 127, scale.ravel(), rtol=1e-5))
        if found:
            return dict(found, kind="int8", axis=reduce_axis)
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True, help="model name in eval/models.toml")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    registry = tomllib.loads((PROJECT_ROOT / "eval" / "models.toml").read_text(encoding="utf-8"))
    lock = json.loads((PROJECT_ROOT / registry["lock_file"]).read_text(encoding="utf-8"))
    spec = next(entry for entry in registry["model"] if entry["name"] == args.model)
    source = PROJECT_ROOT / registry["cache_dir"] / spec["id"] / spec["revision"]
    weight_files = [name for name in spec["files"] if name.endswith(".safetensors")]
    tensors = {(file, name): values for file in weight_files for name, values in read_tensors(source / file)}
    with tempfile.TemporaryDirectory() as temporary:
        graph = export_int8(source, Path(temporary))
    initializers = {item.name: numpy_helper.to_array(item) for item in graph.graph.initializer}
    rules, offset = [], 0
    for item in graph.graph.initializer:
        values = initializers[item.name]
        if values.nbytes <= INLINE_BYTES:
            continue
        stem = item.name.removesuffix("_quantized").removesuffix("_scale").removesuffix("_zero_point")
        if item.name.endswith("_zero_point"):
            rule = {"kind": "zeros"} if not np.any(values) else None
        elif stem != item.name:
            weight = quantized_rule(tensors, initializers[f"{stem}_quantized"], initializers[f"{stem}_scale"], initializers[f"{stem}_zero_point"])
            rule = dict(weight, kind="int8_scale") if weight and item.name.endswith("_scale") else weight
        else:
            found = locate(tensors, values.shape, lambda w: np.array_equal(w, values))
            rule = dict(found, kind="float32") if found else None
        if rule is None:
            raise ValueError(f"no conversion rule for {item.name} {values.dtype} {values.shape}")
        rules.append(dict(rule, offset=offset, bytes=values.nbytes))
        item.ClearField("raw_data")
        item.data_location = TensorProto.EXTERNAL
        del item.external_data[:]
        for key, value in (("location", "weights.bin"), ("offset", offset), ("length", values.nbytes)):
            entry = item.external_data.add()
            entry.key, entry.value = key, str(value)
        offset += -(-values.nbytes // ALIGNMENT) * ALIGNMENT
    for node in graph.graph.node:
        node.ClearField("doc_string")
        del node.metadata_props[:]
    for value in [*graph.graph.value_info, *graph.graph.input, *graph.graph.output, *graph.graph.initializer]:
        value.ClearField("doc_string")
        del value.metadata_props[:]
    del graph.graph.metadata_props[:]
    del graph.graph.value_info[:]
    args.output.mkdir(parents=True, exist_ok=True)
    graph_bytes = graph.SerializeToString(deterministic=True)
    (args.output / "graph.onnx").write_bytes(graph_bytes)
    recipe = {
        "id": spec["id"],
        "revision": spec["revision"],
        "license": spec["license"],
        "expansion_token": "<mask>",
        "files": [
            {"path": name, **lock[f"{spec['id']}@{spec['revision']}/{name}"]} for name in (*RUNTIME_FILES, *weight_files)
        ],
        "graph_sha256": hashlib.sha256(graph_bytes).hexdigest(),
        "weights_bytes": offset,
        "weights": rules,
    }
    with tempfile.TemporaryDirectory() as temporary:
        recipe["weights_sha256"] = build_weights(recipe, source, Path(temporary) / "weights.bin")
    (args.output / "recipe.json").write_text(json.dumps(recipe, indent=1) + "\n", encoding="utf-8")
    print(f"graph {len(graph_bytes):,} bytes, {len(rules)} weight rules, weights {offset:,} bytes")


if __name__ == "__main__":
    main()
