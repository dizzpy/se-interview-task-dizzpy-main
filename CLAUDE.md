# Constraints

Stack: Falcon (ASGI), Astro (static, vanilla TS islands), pylxd, sqlite3 (stdlib, no ORM), TinyFlux. Do not suggest alternatives.
Folder names are fixed: backend/ and dashboard/. This structure was chosen deliberately, do not restructure it.
No new dependency without asking me first and giving a one line justification.
No framework inside dashboard/. No React, no Preact, no Tailwind.
Every SQL query is parameterised.
Every Falcon resource class must declare an auth attribute.
Terminal exec never uses shell=True and never builds a shell string.
Prefer readable code over clever one-liners. I have to defend this in an interview.
Comment style: single-line comments only, one per function or non-obvious block. No multi-line comment blocks anywhere in the code.
Do not write files I did not ask for. No extra README sections, no scaffolding I did not request.
