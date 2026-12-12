# House style

### HOUSE-1 Use the logging module, never print
Library and tool code logs via `logging.getLogger(__name__)`. *Why:* print bypasses log levels and our log shipping.
