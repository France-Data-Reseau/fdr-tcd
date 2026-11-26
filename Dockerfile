FROM python:3.11-slim

# Version déployée (affichée par /health) : docker build --build-arg GIT_SHA=$(git rev-parse --short HEAD)
ARG GIT_SHA=dev
# Version de uv épinglée (reproductibilité du build)
ARG UV_VERSION=0.11.21

# FORWARDED_ALLOW_IPS : proxies dont uvicorn croit les en-têtes X-Forwarded-*
# (IP réelle du client pour la limitation de débit). « * » par défaut (image
# lancée seule, développement) ; en production derrière nginx-proxy,
# docker-compose.prod.yml EXIGE l'IP (ou le sous-réseau) de nginx-proxy.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    GIT_SHA=${GIT_SHA} \
    FORWARDED_ALLOW_IPS="*" \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

RUN pip install --no-cache-dir "uv==${UV_VERSION}"

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

# Code applicatif (tests/docs/kit exclus par .dockerignore) — propriété de
# root, en lecture seule pour l'application
COPY app/ app/
COPY scripts/ scripts/
COPY templates/ templates/
COPY static/ static/

# Utilisateur non-root. Seul /app/data lui appartient (registre des sessions
# révoquées, monté en volume) : le code, les templates et le JS restent non
# modifiables par le processus, et aucune couche n'est dupliquée par un
# chown récursif. Système de fichiers en lecture seule possible : aucune
# écriture hors /app/data et /tmp (tmpfs).
RUN useradd --create-home --uid 1000 fdr2 \
    && mkdir -p /app/data \
    && chown fdr2:fdr2 /app/data
USER fdr2

EXPOSE 8000

# Vivacité sans I/O externe ni curl (absent de slim) : /health ne touche pas Grist
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4).status == 200 else 1)"]

# MONO-WORKER : invariant du projet (cache mémoire et rate limiting) —
# ne JAMAIS ajouter --workers (voir MAINTENANCE.md §A).
# --proxy-headers : l'IP réelle vient du proxy ; les proxies de confiance sont
# lus par uvicorn dans la variable FORWARDED_ALLOW_IPS (voir ENV ci-dessus).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
