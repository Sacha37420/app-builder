FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
EXPOSE 8000
# gunicorn et non runserver (serveur de développement). Réglages et raisons :
# gunicorn.conf.py.
# enregistrer_ia (contrat modal-ia I1.4) : envoie lab-ai.json à oauth-hub ; ne bloque jamais
# le démarrage (code 0 toujours, `|| true` contre un import cassé). Contrat v5 : un `migrate`
# en échec n'ouvre jamais gunicorn.
CMD ["sh", "-c", "python manage.py migrate --no-input && { python manage.py enregistrer_ia || true; } && exec gunicorn -c gunicorn.conf.py config.wsgi:application"]
