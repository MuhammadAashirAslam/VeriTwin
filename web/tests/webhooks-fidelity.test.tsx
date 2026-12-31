import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { WebhooksFidelityView } from "@/components/WebhooksFidelityView";

describe("WebhooksFidelityView", () => {
  it("renders webhooks, creates a subscription, expands delivery payload, and displays coverage & telemetry", async () => {
    const user = userEvent.setup();
    const onCreateWebhook = vi.fn().mockResolvedValue({
      id: "wh_new12345",
      url: "http://127.0.0.1:9000/hook",
      service: "stripe",
      events: ["charge.refunded"],
      secret: "whsec_twin_secret99",
      enabled: true,
    });
    const onDeleteWebhook = vi.fn().mockResolvedValue(undefined);
    const onClearDeliveries = vi.fn().mockResolvedValue(undefined);
    const onClearStubHits = vi.fn().mockResolvedValue(undefined);

    render(
      <WebhooksFidelityView
        twins={["stripe", "github"]}
        subscriptions={[
          {
            id: "wh_abc12345",
            url: "http://127.0.0.1:8888/stripe",
            service: "stripe",
            events: ["charge.refunded"],
            secret: "whsec_***",
            enabled: true,
          },
        ]}
        deliveries={[
          {
            delivery_id: "del_1",
            webhook_id: "wh_abc12345",
            service: "stripe",
            event_type: "charge.refunded",
            url: "http://127.0.0.1:8888/stripe",
            attempts: 1,
            status_code: 200,
            ok: true,
            signature_header: "Stripe-Signature",
            signature_value: "t=1700000000,v1=deadbeefcafebabe",
            payload: { type: "charge.refunded", data: { id: "re_1" } },
            error: null,
            created_at_ns: 1_766_000_000_000_000_000,
          },
        ]}
        coverage={{
          stripe: {
            provider: "stripe",
            mount_prefix: "/stripe",
            implemented_routes: 14,
            by_method: { GET: 6, POST: 8 },
            endpoints: ["GET /v1/charges/{charge_id}", "POST /v1/refunds"],
            declared_stubs: [{ method: "GET", path: "/v1/terminal/readers", reason: "Hardware readers" }],
            absent_paths: [{ method: "*", path: "/api/*", reason: "Not a Stripe API prefix" }],
          },
        }}
        stubHits={{
          total_hits: 3,
          unplanned_hits: 1,
          declared_hits: 1,
          absent_hits: 1,
          unique_endpoints: 3,
          summary: { "GET /v1/coupons": 1 },
          declared_endpoints: { "GET /v1/terminal/readers": 1 },
          absent_endpoints: { "POST /repos/acme/support/issues/42": 1 },
          recent: [
            {
              service: "stripe",
              endpoint: "GET /v1/coupons",
              kind: "unplanned",
              timestamp_ns: 1_766_000_000_000_000_000,
            },
            {
              service: "stripe",
              endpoint: "GET /v1/terminal/readers",
              kind: "declared",
              timestamp_ns: 1_766_000_001_000_000_000,
            },
            {
              service: "github",
              endpoint: "POST /repos/acme/support/issues/42",
              kind: "absent",
              timestamp_ns: 1_766_000_002_000_000_000,
            },
          ],
        }}
        webhooksUnavailable={false}
        fidelityUnavailable={false}
        onCreateWebhook={onCreateWebhook}
        onDeleteWebhook={onDeleteWebhook}
        onClearDeliveries={onClearDeliveries}
        onClearStubHits={onClearStubHits}
      />,
    );

    // Add webhook via inline form
    await user.type(screen.getByLabelText("Webhook URL"), "http://127.0.0.1:9000/hook");
    await user.clear(screen.getByLabelText("Webhook events"));
    await user.type(screen.getByLabelText("Webhook events"), "charge.refunded");
    await user.click(screen.getByRole("button", { name: "Add webhook" }));

    expect(onCreateWebhook).toHaveBeenCalledWith({
      service: "stripe",
      url: "http://127.0.0.1:9000/hook",
      events: ["charge.refunded"],
    });
    expect(await screen.findByText(/whsec_twin_secret99/)).toBeInTheDocument();

    // Expand delivery payload
    await user.click(screen.getByRole("button", { name: "Toggle payload for charge.refunded" }));
    expect(screen.getByText(/Stripe-Signature = t=1700000000,v1=deadbeefcafebabe/)).toBeInTheDocument();
    expect(screen.getByText(/"re_1"/)).toBeInTheDocument();

    // Expand coverage endpoints
    await user.click(screen.getByRole("button", { name: "Expand routes for stripe" }));
    expect(screen.getByText("GET /v1/charges/{charge_id}")).toBeInTheDocument();
    expect(screen.getByText(/Hardware readers/)).toBeInTheDocument();

    // Stub telemetry counts and hit badges
    expect(screen.getByText("unplanned stub")).toBeInTheDocument();
    expect(screen.getByText("declared stub")).toBeInTheDocument();
    expect(screen.getByText("absent 404")).toBeInTheDocument();

    // Clear actions
    await user.click(screen.getByRole("button", { name: "Clear log" }));
    expect(onClearDeliveries).toHaveBeenCalledTimes(1);
    await user.click(screen.getByRole("button", { name: "Clear hits" }));
    expect(onClearStubHits).toHaveBeenCalledTimes(1);
  });
});
