# Cost estimate for the AI

Prices, December 2026, USD per million tokens:

* OpenAI (developers.openai.com/api/docs/pricing): **gpt-6-luna** input $0.10, cached input $0.01, output $0.50;
  gpt-6.1-terra input $1, output $5.
* Anthropic (platform.claude.com/docs/en/about-claude/pricing): **Claude Haiku 5.5** input $0.10, output $0.50,
  cache hit $0.01; Claude Sonnet 5.5 input $2, output $10.

gpt-6-luna and Claude Haiku 5.5 cost the same, so every Haiku figure below also holds for gpt-6-luna. Newer
OpenAI models may spend some extra output tokens reasoning before they answer; the tracer records the real count.

## Token use per call (measured on our prompt)

| Call | Input tokens | Output tokens | When |
| --- | --- | --- | --- |
| Parse one message | about 2,300 (system and reference 1,530, tool schema 560, message 80 to 150, framing) | about 150 | Once per new message (cached afterwards) |
| Repair retry (rare) | about 2,600 | about 150 | Invalid output only; we assume 5% of messages |
| Optional explanation rewording | about 600 | about 300 | Per replan, if switched on |

Per message, Haiku: 2,300 × $0.10/M + 150 × $0.50/M = **$0.00031**. With prompt caching inside a 5-minute window,
about $0.00012. Sonnet 5.5: about $0.0061.

## Per day, per scenario, per month

| Case | gpt-6-luna or Haiku 5.5 | Sonnet 5.5 |
| --- | --- | --- |
| Simulator day (about 1 message, 3 replans with explanation rewording) | $0.001 | $0.019 |
| One 25-day scenario | **$0.02** | $0.47 |
| Real planning office: 40 messages and 15 replans a day, 22 working days | **$0.34 a month** | $6.75 a month |
| Same, 10x busier (several plants) | $3.40 a month | $67 a month |

Many planners looking at the dashboard add nothing, because parsing happens once per message and is cached.
Planning itself uses no model.

**Choice: gpt-6-luna or Haiku 5.5** for parsing, whichever key is available. The task is short structured extraction, and the output is validated,
cross-checked and retried anyway. Sonnet 5.5 is worth testing on the review queue only (low-confidence or
disputed messages, perhaps 10%), which would add about 20% to the Haiku bill. Either way, the AI cost is a couple of
ringgit a month on Haiku (about $0.34), against tens of thousands of ringgit in avoided penalties.
