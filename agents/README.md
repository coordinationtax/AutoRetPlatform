# Agents

One folder per agent, written by the new-agent golden path (Chapter 6):

    make new-agent ANSWERS=agent.yaml

Argo CD's `harrowquay-agents` ApplicationSet turns every folder here into its own
Application, deployed to `hq-intelligence`. Merging a new folder is deploying it.
