# Storefront conversation demo

Department pages combine catalog browsing with a shopping conversation. Contextual
recommendations (goals, soft preference changes, and feedback) use evidence-cited
writing and semantic review. Direct budget, pagination, inspection, and validated
attribute commands keep the existing fast route. Generated text cannot change
products, filters, or saved feedback. Writing and review share the existing eight
second default deadline; failed or late writing keeps the grounded reply.

The grounded reply now quotes one complete short listing excerpt, acknowledges
saved refinements, and explains how an ambiguous preference can be narrowed. It
never shortens a quote in a way that could drop negation. Listing cautions remain
visible. Compound wedding and walking-duration goals require evidence for each
component; an understated design alone does not establish a wedding match. Exercise
outfits in office searches and unrequested accessory storage cases receive ranking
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
