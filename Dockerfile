FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg git curl unzip ca-certificates fonts-dejavu-core fonts-noto-core fonts-noto-cjk espeak-ng && rm -rf /var/lib/apt/lists/*
# Deno: o yt-dlp precisa de JavaScript para o YouTube; o gerador de PO Token também roda nele
RUN curl -fsSL -o /tmp/deno.zip https://github.com/denoland/deno/releases/latest/download/deno-x86_64-unknown-linux-gnu.zip \
 && unzip -q /tmp/deno.zip -d /usr/local/bin && rm /tmp/deno.zip && deno --version
# Gerador de PO Token (BgUtils) — servidor e plugin na MESMA versão
ARG BGUTIL=2.0.2
RUN git clone -q --depth 1 --single-branch --branch ${BGUTIL} https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /opt/bgutil \
 && cd /opt/bgutil/server && deno install --allow-scripts=npm:canvas --frozen
WORKDIR /app
# 01/12: PyTorch só CPU ANTES de tudo (o tradutor grátis puxava a versão com CUDA: vários GB inúteis sem placa de vídeo)
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch==2.7.1 torchaudio==2.7.1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt "bgutil-ytdlp-pot-provider==${BGUTIL}"
# 01/12: dublagem GRÁTIS realista — Kokoro-82M (voz neural, Apache 2.0) + Demucs (separa voz x trilha, MIT), em CPU.
# demucs sem as dependências fixas antigas (pede torchaudio < 2.1).
RUN pip install --no-cache-dir "kokoro>=0.9.4" soundfile "misaki[en,zh]" \
 && pip install --no-cache-dir --no-deps demucs==4.0.1 \
 && pip install --no-cache-dir dora-search einops julius lameenc openunmix pyyaml tqdm
COPY app/ .
COPY iniciar.sh /iniciar.sh
ENV RIGEL_DADOS=/dados HF_HOME=/dados/modelos TORCH_HOME=/dados/modelos/torch TMPDIR=/dados/tmp PYTHONUNBUFFERED=1
CMD ["sh", "/iniciar.sh"]
