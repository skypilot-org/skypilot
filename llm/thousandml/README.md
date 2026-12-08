<!-- $REMOVE -->
# ThousandML: Fine-tune and serve GCMP adapters on 4-bit models
<!-- $END_REMOVE -->
<!-- $UNCOMMENT# ThousandML: GCMP Adapters on 4-bit Models -->

[ThousandML Training Factory](https://github.com/thousandml/training-factory) fine-tunes open LLMs with **GCMP adapters** on **CQ 4-bit** base models, and serves many adapters from one base model with vLLM.

- **GCMP** is a parameter-efficient adapter that can be used in place of LoRA. On Qwen3.8-27B it has 2.9M trainable parameters vs 159M for LoRA r=32, and the two were tied on all 9 benchmarks the authors ran ([results and significance tests](https://github.com/thousandml/training-factory#results)).
- **CQ** is a 4-bit quantization that needs no calibration data. Ready-made checkpoints are on [Hugging Face](https://huggingface.co/thousandml).
- **Serving:** one GPU serves many GCMP adapters, and each request picks its adapter by name. All adapters stay on the GPU, so there are no adapter slots to tune.

This example trains an adapter on your data and serves it behind an OpenAI-compatible endpoint, on any cloud SkyPilot supports.

> Training Factory is source-available: its scripts are readable Python, while the GCMP and CQ kernels ship compiled. It is free during early access; see its [license](https://github.com/thousandml/training-factory/blob/main/LICENSE.md).

## Prerequisites

Install SkyPilot and check your cloud credentials:

```bash
pip install "skypilot-nightly[runpod]"   # or [aws], [gcp], [kubernetes], ...
sky check
```

Prepare `train.jsonl` with one example per line, either chat messages or plain text:

```json
{"messages": [{"role": "user", "content": "What is SkyPilot?"}, {"role": "assistant", "content": "A system to run AI workloads on any infrastructure."}]}
{"text": "Question: What is GCMP? Answer: An adapter that can replace LoRA."}
```

## Train an adapter

If the model is private or you want faster downloads, add `--secret HF_TOKEN` to the `sky launch` commands below (it reads `HF_TOKEN` from your shell).

```bash
sky launch -c tml-train train.sky.yaml
```

The job downloads the CQ base model (`thousandml/Qwen3-8B-CQ-4bit` by default), trains a GCMP adapter for 200 steps and saves it on the cluster. Use `--env` to change the defaults:

```bash
sky launch -c tml-train train.sky.yaml \
  --env MODEL=thousandml/Qwen3.8-27B-CQ-4bit --env ADAPTER_NAME=support --env MAX_STEPS=500
```

Copy the adapter to your machine (it is a few MB) and stop the cluster:

```bash
rsync -Pavz tml-train:/outputs/ ./adapters/
sky down tml-train
```

For reference, a 20-step run on one A40 with Qwen3-8B took 58 seconds, used 6.8 GiB of GPU memory at peak, and produced a 2.9 MB adapter.

## Serve the adapters

`serve.sky.yaml` serves the base model and every adapter in `./adapters`:

```bash
sky launch -c tml-serve serve.sky.yaml
```

Serve with the same `MODEL` the adapters were trained on. If you trained with `--env MODEL=thousandml/Qwen3.8-27B-CQ-4bit`, pass the same flag here, and to `sky serve up` below. Adapters trained on different base models need separate deployments:

```bash
sky launch -c tml-serve serve.sky.yaml --env MODEL=thousandml/Qwen3.8-27B-CQ-4bit
```

Then send requests. `"model"` selects the adapter by its folder name in `./adapters`, which is the `ADAPTER_NAME` you trained with (`my-adapter` by default, `support` in the example above). `"model": "base"` uses no adapter:

```bash
ENDPOINT=$(sky status --endpoint 8000 tml-serve)
case "$ENDPOINT" in
  http://*|https://*) ;;
  *) ENDPOINT="http://$ENDPOINT" ;;
esac

curl "$ENDPOINT/v1/models"

curl "$ENDPOINT/v1/chat/completions" \
  -H 'Content-Type: application/json' \
  -d '{
    "model": "my-adapter",
    "messages": [{"role": "user", "content": "What is SkyPilot?"}],
    "max_tokens": 256
  }'
```

To add more adapters, run the training step again with a different `ADAPTER_NAME` and copy each one into `./adapters/`. The server loads the adapters when it starts, so restart it to pick up new ones. Cancel the running server first, because a second `sky launch` on the same cluster would wait behind it for the GPU:

```bash
sky cancel -y tml-serve --all
sky launch -c tml-serve serve.sky.yaml
```

All adapters are served from one copy of the base model.

### Serve with autoscaling

The same YAML works with [SkyServe](https://docs.skypilot.co/en/latest/serving/sky-serve.html):

```bash
sky serve up -n tml serve.sky.yaml
sky serve status tml --endpoint
```

With SkyServe, roll out new adapters with `sky serve update tml serve.sky.yaml`.

### Require an API key

By default anyone who can reach port 8000 can use the endpoint. To require a key, pass one as a secret and send it with each request. If a server without a key is already running on the cluster, cancel it first; otherwise it keeps serving without a key while the new one waits for the GPU:

```bash
sky cancel -y tml-serve --all   # only if a server is already running
export VLLM_API_KEY=$(openssl rand -hex 16)
sky launch -c tml-serve serve.sky.yaml --secret VLLM_API_KEY=$VLLM_API_KEY

curl "$ENDPOINT/v1/models" -H "Authorization: Bearer $VLLM_API_KEY"
```

## Clean up

```bash
sky down tml-serve        # or: sky serve down tml
```

## More

- [Training Factory](https://github.com/thousandml/training-factory): results, LoRA training, full-precision and NF4 bases, multi-GPU training.
- [CQ models](https://huggingface.co/thousandml): Qwen3, Qwen3.8, Llama 3.x and more.
- The [`thousandml` CLI](https://pypi.org/project/thousandml/) wraps these two YAMLs into `thousandml train` and `thousandml serve`.
