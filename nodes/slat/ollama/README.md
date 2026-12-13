# ollama

Local LLM API on slat's GTX 1650 (4 GB VRAM), used by the brain stack on
blackveil (`stacks/blackveil/brain`). Internal only: published on slat's
Tailscale IP at port 11434, no Traefik route, no auth. Keep it that way.

## Prerequisites

The NVIDIA driver and Container Toolkit on slat, from the bootstrap `gpu` step:

```
sudo ./bootstrap.sh --role primary --hostname slat --gpu --only gpu
sudo reboot
nvidia-smi                      # should list the GTX 1650
```

## Models

Pull once after the first deploy (stored in `/data/kerch/ollama`):

```
docker exec ollama ollama pull qwen3:4b          # summaries, ~2.6 GB
docker exec ollama ollama pull nomic-embed-text  # embeddings, 768 dims, ~270 MB
docker exec ollama ollama list
```

qwen3:4b fits the 4 GB card at the 8k context set in compose.yaml. Only one
model stays loaded (`OLLAMA_MAX_LOADED_MODELS=1`), so the worker swaps between
the chat model and the embedder; that costs a few seconds per note and is fine
for a background job.

## Test

From slat:

```
docker exec ollama ollama ps        # PROCESSOR should say 100% GPU while a model runs
```

From blackveil (needs the ACL rule blackveil → slat:11434, see the main README):

```
curl http://slat.tail44f27b.ts.net:11434/api/tags
curl http://slat.tail44f27b.ts.net:11434/api/chat -d '{"model":"qwen3:4b","think":false,"stream":false,"messages":[{"role":"user","content":"Say hi"}]}'
```
