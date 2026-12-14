# Jellyfish skills

Agent skills from [Jellyfish Research](https://jellyfishresearch.substack.com).

## agent-attention

How many coding agents can you actually watch? This skill reads the Claude Code logs on your machine
and shows how many sessions you keep working at once, how long finished agents wait on you, and how
often you let the agent approve its own edits, next to the numbers from our post *Botsitting Doesn't
Scale*. Scheduled tasks run with nobody watching, so they're left out of the numbers; a toggle in
the report adds them back.

Install it in Claude Code:

```
/plugin marketplace add Jellyfish-AI/jellyfish-skills
/plugin install agent-attention@jellyfish-skills
```

Then ask Claude "how many agents can I actually watch?"

Or run the script on its own, no Claude needed:

```bash
python3 skills/agent-attention/attention.py
```

It needs only Python 3. Nothing leaves your machine, and the report holds counts only, never your
prompts or code. It sees only the machine it runs on, and Claude Code keeps 30 days of logs by
default.

## License

MIT. See [LICENSE](LICENSE).
