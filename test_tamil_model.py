import warnings
warnings.filterwarnings("ignore")
import time

import torch
from transformers import pipeline

MODEL = "vasista22/whisper-tamil-large-v2"
AUDIO = "/tmp/asrval/loudnorm_only.wav"  # same clip large-v3 saw

device = "mps" if torch.backends.mps.is_available() else "cpu"
print(f"[tamil-model] loading {MODEL} on {device} ...")
t0 = time.time()
asr = pipeline(
    "automatic-speech-recognition",
    model=MODEL,
    device=device,
    chunk_length_s=30,
    torch_dtype=torch.float32,
)
# vasista22 fine-tune ships an empty suppress_tokens which trips newer
# transformers (suppress_tokens[-2]); null it and set the Tamil decoder prompt.
prompt_ids = asr.tokenizer.get_decoder_prompt_ids(language="ta", task="transcribe")
for obj in (asr.model.generation_config, asr.model.config):
    obj.suppress_tokens = None
    obj.begin_suppress_tokens = None
    obj.forced_decoder_ids = prompt_ids

print(f"[tamil-model] loaded in {time.time()-t0:.1f}s, transcribing 90s clip ...")
t0 = time.time()
out = asr(AUDIO, generate_kwargs={"suppress_tokens": None, "begin_suppress_tokens": None})
print(f"[tamil-model] transcribed in {time.time()-t0:.1f}s\n")
print("===== vasista22/whisper-tamil-large-v2 (full text) =====")
print(out["text"].strip())
