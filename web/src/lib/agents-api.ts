"use client";

import { api } from "./api";

export type AutonomyMode = "assistant" | "copilot" | "supervised" | "autonomous";

export interface AgentToolSummary {
  name: string;
  risk: "read" | "write" | "execute";
  requires_approval: boolean;
  description: string;
}

export interface AgentInfo {
  slug: string;
  name: string;
  description: string;
  category: string;
  version: number;
  status: "active" | "paused" | "disabled";
  autonomy_mode: AutonomyMode;
  allowed_roles: string[];
  allowed_tools: AgentToolSummary[];
  max_steps: number;
  timeout_s: number;
}

export interface AgentRun {
  id: string;
  agent_slug: string;
  parent_run_id: string | null;
  user_id: string;
  user_role: string;
  autonomy_mode: AutonomyMode;
  goal: string;
  understood_intent: string;
  status: "queued" | "running" | "waiting_approval" | "completed" | "failed" | "cancelled";
  plan: Record<string, unknown>[];
  accessed_resources: string[];
  actions_taken: Record<string, unknown>[];
  result_summary: string;
  result_data: Record<string, unknown>;
  error: string | null;
  tokens_used?: number;
  cost_usd?: number;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
}

export interface AgentStep {
  id: string;
  run_id: string;
  step_index: number;
  step_type: string;
  agent_slug: string;
  tool_name: string | null;
  input_data: Record<string, unknown>;
  output_data: Record<string, unknown>;
  status: string;
  error: string | null;
  duration_ms: number;
  created_at: string;
}

export interface AgentApproval {
  id: string;
  run_id: string;
  step_id: string | null;
  agent_slug: string;
  tool_name: string;
  action_summary: string;
  arguments: Record<string, unknown>;
  requested_by_user_id: string;
  required_role: string;
  status: "pending" | "approved" | "rejected" | "expired";
  decided_by_user_id: string | null;
  decision_note: string;
  expires_at: string;
  decided_at: string | null;
  created_at: string;
}

export interface AgentRunDetail {
  run: AgentRun;
  steps: AgentStep[];
  approvals: AgentApproval[];
}

export interface AgentAutomationRule {
  id: string;
  name: string;
  agent_slug: string;
  trigger_type: "event" | "schedule" | "manual";
  trigger_config: Record<string, unknown>;
  goal_template: string;
  autonomy_mode: AutonomyMode;
  owner_id: string;
  is_active: boolean;
  last_run_at: string | null;
  created_at: string;
}

export interface AgentAuditEvent {
  id: string;
  run_id: string | null;
  user_id: string;
  user_role: string;
  agent_slug: string;
  action: string;
  resource: string;
  outcome: string;
  details: Record<string, unknown>;
  event_hash: string;
  created_at: string;
}

export const listAgents = () => api<{ agents: AgentInfo[] }>("/agents");

export const patchAgent = (
  slug: string,
  body: Partial<{ status: string; autonomy_mode: AutonomyMode; max_steps: number }>
) =>
  api<AgentInfo>(`/agents/${slug}`, {
    method: "PATCH",
    body: JSON.stringify(body),
  });

export const createAgentRun = (body: {
  goal: string;
  agent_slug?: string;
  autonomy_mode?: AutonomyMode;
  idempotency_key?: string;
}) =>
  api<AgentRunDetail>("/agents/runs", {
    method: "POST",
    body: JSON.stringify(body),
  });

export const listAgentRuns = (limit = 30) =>
  api<{ runs: AgentRun[] }>(`/agents/runs?limit=${limit}`);

export const getAgentRun = (runId: string) =>
  api<AgentRunDetail>(`/agents/runs/${runId}`);

export const cancelAgentRun = (runId: string) =>
  api<AgentRun>(`/agents/runs/${runId}/cancel`, { method: "POST" });

export const retryAgentRun = (runId: string) =>
  api<AgentRunDetail>(`/agents/runs/${runId}/retry`, { method: "POST" });

export const listApprovals = (status = "pending") =>
  api<{ approvals: AgentApproval[] }>(`/agents/approvals?status=${status}`);

export const decideApproval = (
  approvalId: string,
  decision: "approve" | "reject",
  note = ""
) =>
  api<{ approval: AgentApproval; run: AgentRun }>(
    `/agents/approvals/${approvalId}/decide`,
    {
      method: "POST",
      body: JSON.stringify({ decision, note }),
    }
  );

export const listAgentRules = () =>
  api<{ rules: AgentAutomationRule[] }>("/agents/rules");

export const createAgentRule = (body: {
  name: string;
  agent_slug: string;
  trigger_type: "event" | "schedule" | "manual";
  trigger_config?: Record<string, unknown>;
  goal_template: string;
  autonomy_mode: AutonomyMode;
}) =>
  api<AgentAutomationRule>("/agents/rules", {
    method: "POST",
    body: JSON.stringify(body),
  });

export const patchAgentRule = (ruleId: string, body: { is_active?: boolean }) =>
  api<AgentAutomationRule>(`/agents/rules/${ruleId}`, {
    method: "PATCH",
    body: JSON.stringify(body),
  });

export const deleteAgentRule = (ruleId: string) =>
  api<void>(`/agents/rules/${ruleId}`, { method: "DELETE" });

export const runAgentRule = (ruleId: string) =>
  api<AgentRunDetail>(`/agents/rules/${ruleId}/run`, { method: "POST" });

export const listAgentAudit = (verify = false) =>
  api<{
    events: AgentAuditEvent[];
    chain?: { valid: boolean; checked: number; broken_at_id: string | null };
  }>(`/agents/audit?limit=60&verify=${verify ? "true" : "false"}`);
