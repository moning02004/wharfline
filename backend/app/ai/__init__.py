"""AI: explains failures, answers questions and lets outside agents use Wharfline.

It reads, explains and proposes. Anything that changes a server goes through the same permissions and approvals as a
person's click, and a job with 운영 보호 always becomes an approval request (store.can).

  scrub      hides secrets in everything that leaves for an AI
  explain    why a run failed and what to do, from rules alone (works without any AI)
  provider   the AI service behind one thin interface: Claude, or examples in the local demo
  tools      what an AI may look at and ask for; shared by the MCP endpoint and the assistant
  tokens     API tokens for outside agents
"""
