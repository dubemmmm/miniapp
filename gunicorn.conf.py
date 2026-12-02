# gunicorn.conf.py
bind = '0.0.0.0:8080'
# One process, several threads. A chat answer streams for 10-20 seconds; with
# the old single sync worker that froze the site for everyone else. Threads
# cost far less memory than extra processes, and one process keeps the
# in-memory cache (chat rate limits, Airtable cache) shared by every request.
worker_class = 'gthread'
workers = 1
threads = 8
timeout = 120         # Increase timeout to 120 seconds for sync tasks
loglevel = 'info'     # Log level for debugging
accesslog = '-'       # Log access to stdout
errorlog = '-'        # Log errors to stdout
