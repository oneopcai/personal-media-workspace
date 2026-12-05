"""Run the Qwen3-ASR OpenVINO IR graphs for one PCM segment.

The product owns chunk scheduling, subtitle alignment and file output.
This adapter translates the Qwen processor's tensors into IR inputs.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import openvino as ov
from qwen_asr.core.transformers_backend.modeling_qwen3_asr import (
    SinusoidsPositionEmbedding,
    _get_feat_extract_output_lengths,
)
from qwen_asr.core.transformers_backend.processing_qwen3_asr import Qwen3ASRProcessor
from qwen_asr.inference.utils import SAMPLE_RATE, parse_asr_output, split_audio_into_chunks
from model_layout import graph_path

_RUNTIME = ov.Core()
_PREFILL_SIZE = 256


def _compile_graph(root: Path, role: str, device: str):
    return _RUNTIME.compile_model(graph_path(root, role), device)


def make_processor(model_dir: Path):
    return Qwen3ASRProcessor.from_pretrained(str(model_dir), local_files_only=True)


class OVQwen3ASRPipeline:
    """Local inference with a stateful decoder reset between audio segments."""

    def __init__(self, model_dir, device="CPU"):
        root = Path(model_dir)
        thinker = json.loads((root / "config.json").read_text(encoding="utf-8"))["thinker_config"]
        audio = thinker["audio_config"]
        self.audio_token = thinker["audio_token_id"]
        self.window_frames = 2 * audio["n_window"]
        self.encoder_windows = max(1, audio.get("n_window_infer", self.window_frames)
                                   // self.window_frames)
        positions = SinusoidsPositionEmbedding(audio["max_source_positions"], audio["d_model"])
        self.positions = positions.positional_embedding.cpu().numpy()
        self.frontend = _compile_graph(root, "frontend", device)
        self.encoder = _compile_graph(root, "encoder", device)
        self.embedding = _compile_graph(root, "embedding", device)
        decoder = _compile_graph(root, "decoder", device)
        self.decoder_ports = {port.get_any_name() for port in decoder.inputs}
        self.position_rank = len(decoder.input("position_ids").partial_shape)
        self.decoder = decoder.create_infer_request()

    def _encode_waveform(self, features: np.ndarray, length: int) -> np.ndarray:
        if length <= 0:
            raise ValueError("The audio processor returned no usable frames")
        windows = np.split(features[:, :length], range(self.window_frames, length, self.window_frames),
                           axis=1)
        frames_per_window = np.asarray([window.shape[1] for window in windows], dtype=np.int64)
        longest = int(frames_per_window.max())
        stack = np.zeros((len(windows), features.shape[0], longest), dtype=np.float32)
        for row, window in enumerate(windows):
            stack[row, :, :window.shape[1]] = window

        embedded = self.frontend([stack])[0]
        audio_tokens = _get_feat_extract_output_lengths(frames_per_window)
        position = self.positions[:embedded.shape[1]]
        # Padding serves the convolution batch only, so remove it before the encoder.
        embedded = np.concatenate([
            row[:count] + position[:count] for row, count in zip(embedded, audio_tokens)
        ])
        span = int(audio_tokens.max()) * self.encoder_windows
        encoded = []
        for begin in range(0, len(embedded), span):
            window = np.ascontiguousarray(embedded[begin:begin + span], dtype=np.float32)
            feed = {"hidden_states": window,
                    "cu_seqlens": np.array([0, len(window)], dtype=np.int32)}
            encoded.append(np.array(self.encoder(feed)[0], copy=True))
        return np.concatenate(encoded)

    def _decode_step(self, embeddings: np.ndarray, mask: np.ndarray, positions: np.ndarray) -> int:
        if self.position_rank == 3:
            positions = np.repeat(positions[np.newaxis, :, :], 3, axis=0)
        feed = {
            "inputs_embeds": np.ascontiguousarray(embeddings, dtype=np.float32),
            "attention_mask": np.ascontiguousarray(mask, dtype=np.int64),
            "position_ids": np.ascontiguousarray(positions, dtype=np.int64),
        }
        if "beam_idx" in self.decoder_ports:
            feed["beam_idx"] = np.arange(embeddings.shape[0], dtype=np.int32)
        self.decoder.infer(feed)
        return int(np.argmax(self.decoder.get_tensor("logits").data[0, -1]))

    def transcribe_audio(self, audio, processor, max_new_tokens=768):
        messages = [
            {"role": "system", "content": ""},
            {"role": "user", "content": [{"type": "audio", "audio": audio}]},
        ]
        prompt = processor.apply_chat_template(messages, add_generation_prompt=True, tokenize=False)
        prepared = processor(text=[prompt], audio=[audio], return_tensors="np", padding=True)
        encoded = self._encode_waveform(prepared["input_features"][0],
                                        int(prepared["feature_attention_mask"][0].sum()))
        ids = prepared["input_ids"].astype(np.int64)
        embeddings = np.array(self.embedding([ids])[0], copy=True)
        slots = np.flatnonzero(ids[0] == self.audio_token)
        if len(slots) != len(encoded):
            raise ValueError(f"Audio placeholder count {len(slots)} does not match IR output {len(encoded)}")
        embeddings[0, slots] = encoded
        mask = prepared["attention_mask"].astype(np.int64)
        positions = np.maximum(0, np.cumsum(mask, axis=1) - 1)
        self.decoder.reset_state()
        token = None
        for first in range(0, ids.shape[1], _PREFILL_SIZE):
            last = min(ids.shape[1], first + _PREFILL_SIZE)
            token = self._decode_step(embeddings[:, first:last], mask[:, :last], positions[:, first:last])

        tokenizer = processor.tokenizer
        stop = {tokenizer.eos_token_id}
        for name in ("<|im_end|>", "<|endoftext|>"):
            candidate = tokenizer.convert_tokens_to_ids(name)
            if candidate != tokenizer.unk_token_id:
                stop.add(candidate)
        output = []
        for index in range(max_new_tokens):
            if token is None or token in stop:
                break
            output.append(token)
            if index + 1 == max_new_tokens:
                break
            token_embedding = self.embedding([np.array([[token]], dtype=np.int64)])[0]
            mask = np.pad(mask, ((0, 0), (0, 1)), constant_values=1)
            position = np.array([[int(mask.sum()) - 1]], dtype=np.int64)
            token = self._decode_step(token_embedding, mask, position)
        decoded = tokenizer.decode(output, skip_special_tokens=True)
        language, text = parse_asr_output(decoded, user_language=None)
        return {"text": text, "language": language, "generated_tokens": len(output)}
