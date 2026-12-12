# cyberbee-print-intake

PDF + order JSON upload endpoint for `cyberbee-print-site`.

- `GET /health` — health check
- `POST /upload` — `multipart/form-data` (`file` PDF + `order` JSON or individual form fields)
- `GET /orders` / `GET /orders/{id}` / `GET /orders/{id}/pdf` — bearer-gated (`INTAKE_READ_TOKEN`)
