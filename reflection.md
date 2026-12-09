## Reflection

1. **U2 and P2 changed after I read the Strands source.** I first assumed the shared chat history from the controller code alone. Reading `Agent.messages` (Strands 1.23.0) confirmed it. It also showed a non-blocking `_invocation_lock`, so the shared agent rejects concurrent requests as well as leaking history.
2. **I now state what I ran and what I only read.** U2 says "read in the code, not yet run", and I would run a two-user test first.
3. **Next time I would check each claim against the pinned commit before writing it,** instead of fixing contradictions afterwards.