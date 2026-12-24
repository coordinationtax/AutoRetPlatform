# ${{ values.name }}

Instructions for the agent serving the `${{ values.decision }}` decision. Write what the agent
should consider and how it should explain its proposals. Do not write limits or permissions
here: they live in `decisions/${{ values.decision }}/contract.yaml`, where the platform enforces
them. Instructions shape what the agent tries; they never decide what it may do.
