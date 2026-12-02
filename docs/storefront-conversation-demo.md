# Storefront conversation demo

Department pages combine catalog browsing with a shopping conversation. Contextual
recommendations (goals, soft preference changes, and feedback) use evidence-cited
writing and semantic review. Direct budget, pagination, inspection, and validated
attribute commands keep the existing fast route. Generated text cannot change
products, filters, or saved feedback. Writing and review share the existing eight
second default deadline; failed or late writing keeps the grounded reply.
Planner timeouts explain a temporary processing failure and preserve saved
preferences instead of treating an already clear request as missing information.
Local planner/writing cancellations do not trip the provider circuit breaker;
actual provider timeouts, rate limits and failures still do. A cancelled half-open
probe releases its slot without clearing the provider's previous failure history.
Style corrections use positive retrieval wording with rejected properties carried
separately as soft ranking preferences.

The deployed demo uses `COMMERCE_PLANNER_BUDGET_SECONDS=30` after real
NVIDIA planning calls exceeded the previous 12-second limit. This is a bounded
latency/reliability tradeoff, not a guarantee against provider outages. The answer
deadline remains eight seconds and product streaming precedes optional writing.

The grounded reply now quotes one complete short listing excerpt, acknowledges
saved refinements, and explains how an ambiguous preference can be narrowed. It
never shortens a quote in a way that could drop negation. Listing cautions remain
visible. Compound wedding goals require evidence for each
component; an understated design alone does not establish a wedding match. Exercise
outfits in office searches, novelty wedding items, and unrequested storage cases receive ranking
cautions, without becoming user filters or silently relaxing requirements.

Run the focused four-department replay against configured real dependencies:

```sh
.venv/bin/python scripts/evaluate_conversations.py \
  --cases evals/conversations_storefront_demo.json \
  --output data/evaluation/storefront-demo/capture.json
```

This uses isolated conversation storage. Review the actual reply and the first five
cards on every turn, including listing evidence, retained budgets/recipients,
rejections, ingredient uncertainty, and product references. Mechanical assertions
alone do not establish recommendation relevance or natural conversation quality.
Keep captures under ignored `data/evaluation/`; do not commit credentials or real
customer transcripts. Production verification also needs the authenticated frontend,
streamed products, follow-ups, comparison, shortlist, and mobile layout.

Account-persistent wishlists and checkout are outside this demo. The UI shortlist
lasts only for the current department-page visit.
