"""Cloud webhook ingress: verify, normalize and enqueue tracker and forge webhooks.

A delivery from GitHub, Linear or Standupless arrives through API Gateway at
`POST /webhooks/<provider>/<org_id>`. `handler.IngressHandler` checks it in a fixed order
and never does agent work inline:

1. `signatures` verifies the provider's HMAC signature over the raw body, with the org's
   secret for that provider, before anything parses the body. Providers that sign a
   timestamp (Linear, Standupless) must also be inside a short freshness window.
2. `normalize` turns the authenticated payload into `changes.IngressChange`s, unrouted
   events whose idempotency keys use the same `event_key` recipe as the pollers.
3. `aws.DynamoReplayGuard` claims the delivery's signature once per org and provider, so a
   captured request is refused while its record lives, and a change older than that
   record's lifetime is refused as stale.
4. `aws.ChangeQueue` sends one FIFO message per change, grouped by org and source.
   The router (OMNI-49) routes each change to the agents whose scope holds it.

`entrypoint.handler` is the Lambda entry point; it wires the handler to Parameter
Store, DynamoDB and SQS from the environment.

Every change and every key carries the `org_id` from the path, ahead of tenancy
(OMNI-113).
"""
