"use client";

import * as React from "react";
import {
  AlertTriangle,
  Bot,
  CheckCircle2,
  Clock,
  Pause,
  Play,
  RefreshCw,
  Send,
  ShieldCheck,
  Trash2,
  XCircle,
} from "lucide-react";
import { toast } from "sonner";

import { PageContainer } from "@/components/page-container";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Separator } from "@/components/ui/separator";
import { Switch } from "@/components/ui/switch";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import {
  type AgentApproval,
  type AgentAuditEvent,
  type AgentAutomationRule,
  type AgentInfo,
  type AgentRun,
  type AgentRunDetail,
  type AutonomyMode,
  createAgentRule,
  createAgentRun,
  decideApproval,
  deleteAgentRule,
  getAgentRun,
  listAgentAudit,
  listAgentRules,
  listAgentRuns,
  listAgents,
  listApprovals,
  patchAgent,
  patchAgentRule,
  runAgentRule,
} from "@/lib/agents-api";
import { useApp } from "@/lib/store";

function statusVariant(
  status: string
): "default" | "secondary" | "destructive" | "outline" {
  switch (status) {
    case "completed":
    case "active":
    case "approved":
    case "executed":
    case "allowed":
      return "default";
    case "waiting_approval":
    case "pending":
    case "pending_approval":
    case "running":
    case "paused":
      return "secondary";
    case "failed":
    case "denied":
    case "rejected":
    case "disabled":
      return "destructive";
    default:
      return "outline";
  }
}

export default function AgentsWorkspacePage() {
  const { user } = useApp();
  const isAdmin = user?.role === "admin";

  const [agents, setAgents] = React.useState<AgentInfo[]>([]);
  const [runs, setRuns] = React.useState<AgentRun[]>([]);
  const [approvals, setApprovals] = React.useState<AgentApproval[]>([]);
  const [rules, setRules] = React.useState<AgentAutomationRule[]>([]);
  const [auditEvents, setAuditEvents] = React.useState<AgentAuditEvent[]>([]);
  const [chainStatus, setChainStatus] = React.useState<{
    valid: boolean;
    checked: number;
  } | null>(null);

  const [selectedRun, setSelectedRun] = React.useState<AgentRunDetail | null>(null);
  const [loading, setLoading] = React.useState(true);
  const [submitting, setSubmitting] = React.useState(false);

  // Command bar state
  const [goal, setGoal] = React.useState("");
  const [targetAgent, setTargetAgent] = React.useState("auto");
  const [autonomyMode, setAutonomyMode] = React.useState<AutonomyMode>("copilot");

  // New automation rule state
  const [ruleName, setRuleName] = React.useState("");
  const [ruleAgent, setRuleAgent] = React.useState("assistant");
  const [ruleTrigger, setRuleTrigger] = React.useState<"event" | "schedule" | "manual">(
    "schedule"
  );
  const [ruleGoal, setRuleGoal] = React.useState("");

  const refreshAll = React.useCallback(async () => {
    setLoading(true);
    try {
      const [aRes, rRes, apRes, ruRes, auRes] = await Promise.all([
        listAgents(),
        listAgentRuns(30),
        listApprovals("all"),
        listAgentRules(),
        listAgentAudit(isAdmin),
      ]);
      setAgents(aRes.agents);
      setRuns(rRes.runs);
      setApprovals(apRes.approvals);
      setRules(ruRes.rules);
      setAuditEvents(auRes.events);
      if (auRes.chain) setChainStatus(auRes.chain);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to load agent workspace");
    } finally {
      setLoading(false);
    }
  }, [isAdmin]);

  React.useEffect(() => {
    refreshAll();
  }, [refreshAll]);

  async function handleRunSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (!goal.trim()) return;
    setSubmitting(true);
    try {
      const detail = await createAgentRun({
        goal: goal.trim(),
        agent_slug: targetAgent,
        autonomy_mode: autonomyMode,
      });
      setSelectedRun(detail);
      setGoal("");
      toast.success(
        detail.run.status === "waiting_approval"
          ? "Execution paused — awaiting human approval"
          : `Run ${detail.run.status}`
      );
      await refreshAll();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Agent execution failed");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleInspectRun(runId: string) {
    try {
      const detail = await getAgentRun(runId);
      setSelectedRun(detail);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Could not load run details");
    }
  }

  async function handleDecision(approvalId: string, decision: "approve" | "reject") {
    try {
      const res = await decideApproval(approvalId, decision);
      toast.success(
        decision === "approve"
          ? `Approved — run ${res.run.status}`
          : "Approval rejected and run cancelled"
      );
      await refreshAll();
      if (selectedRun?.run.id === res.run.id) {
        const updated = await getAgentRun(res.run.id);
        setSelectedRun(updated);
      }
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Decision failed");
    }
  }

  async function handleToggleAgentStatus(agent: AgentInfo) {
    const nextStatus = agent.status === "active" ? "paused" : "active";
    try {
      await patchAgent(agent.slug, { status: nextStatus });
      toast.success(`${agent.name} is now ${nextStatus}`);
      await refreshAll();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to update agent");
    }
  }

  async function handleCreateRule(e: React.FormEvent) {
    e.preventDefault();
    if (!ruleName.trim() || !ruleGoal.trim()) return;
    try {
      await createAgentRule({
        name: ruleName.trim(),
        agent_slug: ruleAgent,
        trigger_type: ruleTrigger,
        goal_template: ruleGoal.trim(),
        autonomy_mode: "supervised",
      });
      setRuleName("");
      setRuleGoal("");
      toast.success("Automation rule created");
      await refreshAll();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Could not create rule");
    }
  }

  const pendingApprovals = approvals.filter((a) => a.status === "pending");

  return (
    <PageContainer>
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div>
          <h1 className="text-2xl font-semibold tracking-tight">AI Agents Workspace</h1>
          <p className="text-sm text-muted-foreground">
            Specialized, role-governed agents connected to Bohurupi operations, analytics, and
            compliance.
          </p>
        </div>
        <div className="flex items-center gap-2">
          {pendingApprovals.length > 0 && (
            <Badge variant="secondary" className="gap-1">
              <AlertTriangle className="size-3" />
              {pendingApprovals.length} pending approval
              {pendingApprovals.length === 1 ? "" : "s"}
            </Badge>
          )}
          <Button variant="outline" size="sm" onClick={refreshAll} disabled={loading}>
            <RefreshCw className={`size-3.5 ${loading ? "animate-spin" : ""}`} />
            Refresh
          </Button>
        </div>
      </div>

      <Separator className="my-5" />

      {/* Natural-language Command Bar */}
      <form onSubmit={handleRunSubmit} className="space-y-3 border bg-card p-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Label htmlFor="agent-goal" className="text-xs font-medium uppercase tracking-wider text-muted-foreground">
            Issue Agent Request
          </Label>
          <div className="flex flex-wrap items-center gap-2">
            <select
              aria-label="Target agent"
              value={targetAgent}
              onChange={(e) => setTargetAgent(e.target.value)}
              className="h-8 border bg-background px-2 text-xs"
            >
              <option value="auto">Auto (Multi-Agent Orchestrator)</option>
              {agents.map((a) => (
                <option key={a.slug} value={a.slug}>
                  {a.name}
                </option>
              ))}
            </select>
            <select
              aria-label="Autonomy mode"
              value={autonomyMode}
              onChange={(e) => setAutonomyMode(e.target.value as AutonomyMode)}
              className="h-8 border bg-background px-2 text-xs"
            >
              <option value="assistant">Mode A: Assistant (Read-only)</option>
              <option value="copilot">Mode B: Copilot (Confirm writes)</option>
              <option value="supervised">Mode C: Supervised</option>
              <option value="autonomous">Mode D: Autonomous (Policy-gated)</option>
            </select>
          </div>
        </div>
        <div className="flex gap-2">
          <Textarea
            id="agent-goal"
            rows={2}
            value={goal}
            onChange={(e) => setGoal(e.target.value)}
            placeholder="e.g. Analyze this month's usage analytics, check open support tickets, and run a compliance audit"
            className="min-h-[60px] resize-none text-sm"
          />
          <Button type="submit" disabled={submitting || !goal.trim()} className="self-end">
            <Send className="size-4" />
            {submitting ? "Running..." : "Run"}
          </Button>
        </div>
        <div className="flex flex-wrap items-center gap-1.5 pt-1">
          <span className="text-[11px] uppercase tracking-wider text-muted-foreground mr-1">
            Workflows:
          </span>
          {[
            { label: "Daily Briefing", slug: "assistant", prompt: "Prepare my daily executive briefing and usage summary" },
            { label: "30d Usage KPIs", slug: "bi", prompt: "Analyze usage analytics for the last 30 days and highlight key trends" },
            { label: "Webhook Health", slug: "workflow", prompt: "Inspect all webhook subscriptions and report any failed deliveries" },
            ...(isAdmin
              ? [
                  {
                    label: "Ops + Compliance Audit",
                    slug: "auto",
                    prompt: "Analyze this month's usage analytics, check open support tickets, and run a compliance audit",
                  },
                  {
                    label: "Escalate Overdue Tickets",
                    slug: "operations",
                    prompt: "Escalate overdue support tickets older than 24h",
                  },
                ]
              : []),
          ].map((wf) => (
            <Button
              key={wf.label}
              type="button"
              variant="outline"
              size="sm"
              className="h-7 text-xs"
              disabled={submitting}
              onClick={async () => {
                setTargetAgent(wf.slug);
                setGoal(wf.prompt);
                setSubmitting(true);
                try {
                  const detail = await createAgentRun({
                    goal: wf.prompt,
                    agent_slug: wf.slug,
                    autonomy_mode: autonomyMode,
                  });
                  setSelectedRun(detail);
                  toast.success(
                    detail.run.status === "waiting_approval"
                      ? "Workflow paused — awaiting approval"
                      : `Workflow ${detail.run.status}`
                  );
                  await refreshAll();
                } catch (err) {
                  toast.error(err instanceof Error ? err.message : "Workflow failed");
                } finally {
                  setSubmitting(false);
                }
              }}
            >
              {wf.label}
            </Button>
          ))}
        </div>
      </form>

      {/* Main Workspace Tabs */}
      <Tabs defaultValue="workspace" className="mt-6">
        <TabsList>
          <TabsTrigger value="workspace">Executions ({runs.length})</TabsTrigger>
          <TabsTrigger value="agents">Agents ({agents.length})</TabsTrigger>
          <TabsTrigger value="approvals">
            Approvals ({pendingApprovals.length})
          </TabsTrigger>
          <TabsTrigger value="rules">Automations ({rules.length})</TabsTrigger>
          <TabsTrigger value="audit">Audit Log ({auditEvents.length})</TabsTrigger>
        </TabsList>

        {/* Tab 1: Executions + Live Inspector */}
        <TabsContent value="workspace" className="mt-4 space-y-6">
          {selectedRun && (
            <div className="border bg-card p-4 space-y-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Bot className="size-4 text-muted-foreground" />
                  <span className="font-medium text-sm">{selectedRun.run.understood_intent}</span>
                  <Badge variant={statusVariant(selectedRun.run.status)}>
                    {selectedRun.run.status}
                  </Badge>
                </div>
                <span className="text-xs text-muted-foreground font-mono">
                  {selectedRun.run.id.slice(0, 12)} · {selectedRun.run.autonomy_mode}
                  {selectedRun.run.tokens_used
                    ? ` · ${selectedRun.run.tokens_used} tok ($${(selectedRun.run.cost_usd ?? 0).toFixed(5)})`
                    : ""}
                </span>
              </div>

              {selectedRun.run.error && (
                <div className="border border-destructive/40 bg-destructive/5 p-3 text-xs text-destructive">
                  {selectedRun.run.error}
                </div>
              )}

              <div className="grid gap-4 md:grid-cols-2">
                <div>
                  <h3 className="text-xs font-medium uppercase tracking-wider text-muted-foreground mb-1.5">
                    Outcome
                  </h3>
                  <pre className="whitespace-pre-wrap border bg-muted/30 p-3 text-xs leading-relaxed">
                    {selectedRun.run.result_summary || "No summary produced."}
                  </pre>
                </div>
                <div className="space-y-3">
                  <div>
                    <h3 className="text-xs font-medium uppercase tracking-wider text-muted-foreground mb-1.5">
                      Accessed Resources
                    </h3>
                    <div className="flex flex-wrap gap-1.5">
                      {selectedRun.run.accessed_resources.length > 0 ? (
                        selectedRun.run.accessed_resources.map((res) => (
                          <Badge key={res} variant="outline" className="font-mono text-[11px]">
                            {res}
                          </Badge>
                        ))
                      ) : (
                        <span className="text-xs text-muted-foreground">None</span>
                      )}
                    </div>
                  </div>

                  <div>
                    <h3 className="text-xs font-medium uppercase tracking-wider text-muted-foreground mb-1.5">
                      Execution Trace ({selectedRun.steps.length} steps)
                    </h3>
                    <div className="space-y-1">
                      {selectedRun.steps.map((s) => (
                        <div
                          key={s.id}
                          className="flex items-center justify-between border px-2.5 py-1.5 text-xs"
                        >
                          <span className="font-mono">
                            {s.step_index + 1}. {s.tool_name || s.step_type}
                          </span>
                          <div className="flex items-center gap-2">
                            <span className="text-muted-foreground">{s.duration_ms}ms</span>
                            <Badge variant={statusVariant(s.status)}>{s.status}</Badge>
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>
                </div>
              </div>

              {selectedRun.approvals.filter((a) => a.status === "pending").length > 0 && (
                <div className="border-t pt-3 space-y-2">
                  <h3 className="text-xs font-medium uppercase tracking-wider text-muted-foreground">
                    Pending Approval Required
                  </h3>
                  {selectedRun.approvals
                    .filter((a) => a.status === "pending")
                    .map((ap) => (
                      <div
                        key={ap.id}
                        className="flex flex-wrap items-center justify-between gap-2 border p-2.5 text-xs"
                      >
                        <span>{ap.action_summary}</span>
                        <div className="flex gap-2">
                          <Button
                            size="sm"
                            variant="default"
                            onClick={() => handleDecision(ap.id, "approve")}
                          >
                            <CheckCircle2 className="size-3.5" />
                            Approve
                          </Button>
                          <Button
                            size="sm"
                            variant="outline"
                            onClick={() => handleDecision(ap.id, "reject")}
                          >
                            <XCircle className="size-3.5" />
                            Reject
                          </Button>
                        </div>
                      </div>
                    ))}
                </div>
              )}
            </div>
          )}

          <div className="border bg-card">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Agent</TableHead>
                  <TableHead>Goal</TableHead>
                  <TableHead>Mode</TableHead>
                  <TableHead>Status</TableHead>
                  <TableHead className="text-right">Action</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {runs.length === 0 ? (
                  <TableRow>
                    <TableCell colSpan={5} className="text-center text-xs text-muted-foreground py-8">
                      No agent executions yet. Issue a request above to start.
                    </TableCell>
                  </TableRow>
                ) : (
                  runs.map((r) => (
                    <TableRow key={r.id}>
                      <TableCell className="font-mono text-xs">{r.agent_slug}</TableCell>
                      <TableCell className="max-w-md truncate text-xs">{r.goal}</TableCell>
                      <TableCell className="text-xs text-muted-foreground">{r.autonomy_mode}</TableCell>
                      <TableCell>
                        <Badge variant={statusVariant(r.status)}>{r.status}</Badge>
                      </TableCell>
                      <TableCell className="text-right">
                        <Button
                          variant="ghost"
                          size="sm"
                          onClick={() => handleInspectRun(r.id)}
                        >
                          Inspect
                        </Button>
                      </TableCell>
                    </TableRow>
                  ))
                )}
              </TableBody>
            </Table>
          </div>
        </TabsContent>

        {/* Tab 2: Agent Registry */}
        <TabsContent value="agents" className="mt-4">
          <div className="border bg-card divide-y">
            {agents.map((a) => (
              <div key={a.slug} className="p-4 flex flex-col gap-3 md:flex-row md:items-start md:justify-between">
                <div className="space-y-1 max-w-2xl">
                  <div className="flex items-center gap-2">
                    <span className="font-medium text-sm">{a.name}</span>
                    <Badge variant={statusVariant(a.status)}>{a.status}</Badge>
                    <Badge variant="outline" className="text-[11px]">
                      v{a.version} · {a.autonomy_mode}
                    </Badge>
                  </div>
                  <p className="text-xs text-muted-foreground">{a.description}</p>
                  <div className="flex flex-wrap gap-1.5 pt-1">
                    {a.allowed_tools.map((t) => (
                      <Badge key={t.name} variant="outline" className="font-mono text-[11px]">
                        {t.name}
                        {t.requires_approval ? " (approval)" : ""}
                      </Badge>
                    ))}
                  </div>
                </div>
                {isAdmin && (
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() => handleToggleAgentStatus(a)}
                  >
                    {a.status === "active" ? (
                      <>
                        <Pause className="size-3.5" /> Pause
                      </>
                    ) : (
                      <>
                        <Play className="size-3.5" /> Resume
                      </>
                    )}
                  </Button>
                )}
              </div>
            ))}
          </div>
        </TabsContent>

        {/* Tab 3: Approvals */}
        <TabsContent value="approvals" className="mt-4">
          <div className="border bg-card">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Agent / Tool</TableHead>
                  <TableHead>Action</TableHead>
                  <TableHead>Status</TableHead>
                  <TableHead className="text-right">Decision</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {approvals.length === 0 ? (
                  <TableRow>
                    <TableCell colSpan={4} className="text-center text-xs text-muted-foreground py-8">
                      No approval requests recorded.
                    </TableCell>
                  </TableRow>
                ) : (
                  approvals.map((ap) => (
                    <TableRow key={ap.id}>
                      <TableCell className="font-mono text-xs">
                        {ap.agent_slug} / {ap.tool_name}
                      </TableCell>
                      <TableCell className="text-xs max-w-md">{ap.action_summary}</TableCell>
                      <TableCell>
                        <Badge variant={statusVariant(ap.status)}>{ap.status}</Badge>
                      </TableCell>
                      <TableCell className="text-right">
                        {ap.status === "pending" ? (
                          <div className="flex justify-end gap-2">
                            <Button
                              size="sm"
                              onClick={() => handleDecision(ap.id, "approve")}
                            >
                              Approve
                            </Button>
                            <Button
                              size="sm"
                              variant="outline"
                              onClick={() => handleDecision(ap.id, "reject")}
                            >
                              Reject
                            </Button>
                          </div>
                        ) : (
                          <span className="text-xs text-muted-foreground">
                            {ap.decision_note || "Decided"}
                          </span>
                        )}
                      </TableCell>
                    </TableRow>
                  ))
                )}
              </TableBody>
            </Table>
          </div>
        </TabsContent>

        {/* Tab 4: Automation Rules */}
        <TabsContent value="rules" className="mt-4 space-y-4">
          <form onSubmit={handleCreateRule} className="border bg-card p-4 grid gap-3 md:grid-cols-4">
            <Input
              placeholder="Rule name (e.g. Hourly Ticket Check)"
              value={ruleName}
              onChange={(e) => setRuleName(e.target.value)}
            />
            <select
              aria-label="Rule agent"
              value={ruleAgent}
              onChange={(e) => setRuleAgent(e.target.value)}
              className="h-9 border bg-background px-2 text-xs"
            >
              {agents.map((a) => (
                <option key={a.slug} value={a.slug}>
                  {a.name}
                </option>
              ))}
            </select>
            <select
              aria-label="Trigger type"
              value={ruleTrigger}
              onChange={(e) =>
                setRuleTrigger(e.target.value as "event" | "schedule" | "manual")
              }
              className="h-9 border bg-background px-2 text-xs"
            >
              <option value="schedule">Scheduled (Hourly Worker)</option>
              <option value="event">Event-driven</option>
              <option value="manual">Manual</option>
            </select>
            <div className="flex gap-2">
              <Input
                placeholder="Goal template"
                value={ruleGoal}
                onChange={(e) => setRuleGoal(e.target.value)}
              />
              <Button type="submit" size="sm">
                Add
              </Button>
            </div>
          </form>

          <div className="border bg-card">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Name</TableHead>
                  <TableHead>Agent</TableHead>
                  <TableHead>Trigger</TableHead>
                  <TableHead>Goal</TableHead>
                  <TableHead>Active</TableHead>
                  <TableHead className="text-right">Delete</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rules.length === 0 ? (
                  <TableRow>
                    <TableCell colSpan={6} className="text-center text-xs text-muted-foreground py-8">
                      No automation rules configured.
                    </TableCell>
                  </TableRow>
                ) : (
                  rules.map((r) => (
                    <TableRow key={r.id}>
                      <TableCell className="text-xs font-medium">{r.name}</TableCell>
                      <TableCell className="font-mono text-xs">{r.agent_slug}</TableCell>
                      <TableCell className="text-xs">
                        <Badge variant="outline">{r.trigger_type}</Badge>
                      </TableCell>
                      <TableCell className="text-xs max-w-xs truncate">{r.goal_template}</TableCell>
                      <TableCell>
                        <Switch
                          checked={r.is_active}
                          onCheckedChange={async (checked) => {
                            await patchAgentRule(r.id, { is_active: checked });
                            await refreshAll();
                          }}
                        />
                      </TableCell>
                      <TableCell className="text-right">
                        <div className="flex justify-end gap-1">
                          <Button
                            variant="outline"
                            size="sm"
                            className="h-7 text-xs"
                            onClick={async () => {
                              try {
                                const detail = await runAgentRule(r.id);
                                setSelectedRun(detail);
                                toast.success(`Rule executed (${detail.run.status})`);
                                await refreshAll();
                              } catch (err) {
                                toast.error(err instanceof Error ? err.message : "Rule execution failed");
                              }
                            }}
                          >
                            <Play className="size-3" />
                            Run now
                          </Button>
                          <Button
                            variant="ghost"
                            size="icon-sm"
                            aria-label={`Delete ${r.name}`}
                            onClick={async () => {
                              await deleteAgentRule(r.id);
                              toast.success("Rule deleted");
                              await refreshAll();
                            }}
                          >
                            <Trash2 className="size-3.5" />
                          </Button>
                        </div>
                      </TableCell>
                    </TableRow>
                  ))
                )}
              </TableBody>
            </Table>
          </div>
        </TabsContent>

        {/* Tab 5: Tamper-Evident Audit Log */}
        <TabsContent value="audit" className="mt-4 space-y-3">
          {chainStatus && (
            <div className="flex items-center gap-2 border bg-card px-3 py-2 text-xs">
              <ShieldCheck
                className={`size-4 ${chainStatus.valid ? "text-emerald-600" : "text-destructive"}`}
              />
              <span>
                Hash-chain integrity:{" "}
                <strong>{chainStatus.valid ? "VERIFIED" : "BROKEN"}</strong> ({chainStatus.checked}{" "}
                events checked)
              </span>
            </div>
          )}
          <div className="border bg-card">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Time</TableHead>
                  <TableHead>Agent</TableHead>
                  <TableHead>Action</TableHead>
                  <TableHead>Resource</TableHead>
                  <TableHead>Outcome</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {auditEvents.length === 0 ? (
                  <TableRow>
                    <TableCell colSpan={5} className="text-center text-xs text-muted-foreground py-8">
                      No audit events recorded yet.
                    </TableCell>
                  </TableRow>
                ) : (
                  auditEvents.map((ev) => (
                    <TableRow key={ev.id}>
                      <TableCell className="text-xs text-muted-foreground whitespace-nowrap">
                        <Clock className="inline size-3 mr-1" />
                        {new Date(ev.created_at).toLocaleTimeString()}
                      </TableCell>
                      <TableCell className="font-mono text-xs">{ev.agent_slug}</TableCell>
                      <TableCell className="font-mono text-xs">{ev.action}</TableCell>
                      <TableCell className="font-mono text-xs">{ev.resource || "—"}</TableCell>
                      <TableCell>
                        <Badge variant={statusVariant(ev.outcome)}>{ev.outcome}</Badge>
                      </TableCell>
                    </TableRow>
                  ))
                )}
              </TableBody>
            </Table>
          </div>
        </TabsContent>
      </Tabs>
    </PageContainer>
  );
}
