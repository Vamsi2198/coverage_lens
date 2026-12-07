"""Live backend: a real agentic-analytics stack for Coverage Lens to measure.

Replaces the keyword-scripted mock with:
  - engine.py:  real SQL execution of search-token queries (sqlite3, stdlib)
  - agent.py:   a real LLM doing question -> search tokens -> narration
                (Gemini free tier, any OpenAI-compatible endpoint, or a
                deterministic offline fallback so the demo never dies on stage)
  - live_thoughtspot.py: serves ThoughtSpot's MCP (Spotter 3) + REST v2 shapes
"""
