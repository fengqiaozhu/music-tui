FROM python:3.12-slim
# Tsinghua mirror: official PyPI is unreachable/filtered from some networks
# (pycryptodome resolves to "from versions: none" there, verified 2026-12-28).
RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple \
    "requests>=2.32,<3" "pycryptodome>=3.20,<4" "mutagen>=1.47,<2" \
 && useradd -m -u 10001 app
WORKDIR /app
COPY --chmod=0644 app.py lenomusic_cli.py ./
USER app
EXPOSE 8331
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python3 -c "import urllib.request,os;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8331')+'/health',timeout=3)"
CMD ["python3", "app.py"]
