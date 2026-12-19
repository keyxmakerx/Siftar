# Security

Please report vulnerabilities privately through GitHub's
"Report a vulnerability" button on this repository, not in a public issue.
Do not include any real library content in a report.

## Model

- Containers run as UID 1000, read-only, with all capabilities dropped and
  `no-new-privileges`.
- Workers sit on an internal network with no route out. Only the model fetcher
  reaches the internet, and only Hugging Face.
- Immich keys are least-privilege, one per instance and role, read from 0600
  files; group- or world-readable key files are refused.
- Plain HTTP is accepted only for private addresses; anything else needs HTTPS
  with a valid certificate.
- Model files are pinned by SHA-256 and loaded as ONNX or GGUF only, never
  pickle.

## Reviews

Code reviews so far were done by an AI assistant. No human security review has
been done yet.
