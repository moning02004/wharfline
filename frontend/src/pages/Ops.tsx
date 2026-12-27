import { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api, errMsg } from "../lib/api";
import { useApi, useApp } from "../lib/app";
import { since, stamp } from "../lib/time";
import type { OpsActionRow, OpsActions, OpsMode, OpsOverview, OpsRule } from "../lib/types";
import { ModalBody, ModalFoot, ModalHead } from "../components/Modal";
import { EventCard } from "../components/FailureCard";
import { Icon } from "../components/Icon";
import { useRun } from "../modals/RunModals";
import { Banner, Button, Card, CardHeader, Check, Chip, Dot, Empty, Field, Hint, Input, Loading, PageHeader, Seg, TableWrap, cx } from "../components/ui";

type Tone = "neutral" | "ok" | "warn" | "bad" | "accent";

const MODES: Record<OpsMode, { label: string; tone: Tone }> = {
  off: { label: "끔", tone: "neutral" },
  observe: { label: "관찰", tone: "accent" },
  on: { label: "켬", tone: "ok" },
};

/** What a decision came to, in one word. */
const STATES: Record<OpsActionRow["state"], { label: string; tone: Tone; pulse?: boolean }> = {
  planned: { label: "기다리는 중", tone: "accent", pulse: true },
  running: { label: "하는 중", tone: "accent", pulse: true },
  waiting_approval: { label: "승인 대기", tone: "warn", pulse: true },
  ok: { label: "완료", tone: "ok" },
  failed: { label: "실패", tone: "bad" },
  unknown: { label: "확인 필요", tone: "warn" },
  skipped: { label: "건너뜀", tone: "neutral" },
  observed: { label: "관찰만", tone: "neutral" },
};

const did = (a: OpsActionRow): string => {
  if (a.action === "notify") return a.phase === "over" ? "해결됐다고 알림" : "알림 보냄";
  return { retry: "다시 배포", rollback: "이전 버전으로 되돌리기", deploy: "놓친 이미지 배포", pause_hook: "자동 배포 멈추기" }[a.action] ?? a.action;
};

/** 관리 › 자동 대응: the built-in rules, and what they did. */
export function Ops() {
  const { can, runAction } = useApp();
  const [tab, setTab] = useState<"rules" | "history">("rules");
  const nav = useNavigate();
  const { data } = useApi<OpsOverview>(can("ops") ? "/ops/rules" : null, 15000);
  if (!can("ops")) return <Banner icon="lock">자동 대응은 Owner와 Admin만 볼 수 있어요.</Banner>;
  if (!data) return <Loading />;
  const acts = data.rules.some((r) => r.group === "act");
  const stuck = data.health.enabled && !data.health.ok;

  return (
    <>
      <PageHeader title="자동 대응" desc="문제를 알아채면 정해 둔 일을 해요.">
        {!data.paused && acts && (
          <Button icon="x" onClick={() => runAction(() => api.post("/ops/pause"), "자동 대응을 멈췄어요")}>
            모두 멈추기
          </Button>
        )}
      </PageHeader>
      {data.paused && (
        <Banner tone="warn" icon="alert" title="자동 대응을 멈췄어요">
          <span className="flex items-center gap-x-3 gap-y-1.5 flex-wrap">
            <span>
              {[data.paused.by, data.paused.at && since(data.paused.at), data.paused.reason].filter(Boolean).join(" · ")} · 문제를 알아채고 알리는 일은 계속해요.
            </span>
            {!data.forcedOff && can("admin") && (
              <Button size="sm" onClick={() => runAction(() => api.post("/ops/resume"), "자동 대응을 다시 켰어요")}>
                다시 켜기
              </Button>
            )}
          </span>
        </Banner>
      )}
      {stuck && (
        <Banner tone="warn" icon="alert" title="문제를 살피는 일이 멈췄어요">
          {data.health.at ? `${since(data.health.at)}부터 멈춰 있어요. ` : ""}Wharfline 서버 로그를 확인해 주세요.
        </Banner>
      )}
      {!data.health.enabled && <Banner icon="info">서버 설정(WHARFLINE_OPS_LOOP=0)으로 꺼져 있어서 문제를 살피지 않아요.</Banner>}
      {data.channels.length === 0 && (
        <Banner tone="warn" icon="bell" title="알림을 받을 곳이 없어요">
          <span className="flex items-center gap-x-3 gap-y-1.5 flex-wrap">
            ntfy, Slack, Discord 중 하나를 켜면 문제가 생겼을 때 바로 알려 드려요.
            {can("admin") && (
              <Button size="sm" onClick={() => nav("/notify")}>
                배포 알림 설정
              </Button>
            )}
          </span>
        </Banner>
      )}
      <div>
        <Seg
          options={[
            { value: "rules", label: "규칙" },
            { value: "history", label: "기록" },
          ]}
          value={tab}
          onChange={setTab}
        />
      </div>
      {tab === "rules" ? <Rules data={data} /> : <History withActs={acts} />}
    </>
  );
}

const GROUPS: [OpsRule["group"], string, string][] = [
  ["notify", "알리기", "서버를 바꾸지 않아요"],
  ["act", "대신 하기", "정해 둔 조건이 모두 맞을 때만 해요"],
];

function week(r: OpsRule): string {
  const n = (k: string) => r.week[k] ?? 0;
  if (r.group === "notify") return n("ok") ? `지난 7일 동안 ${n("ok")}번 알렸어요` : "";
  if (r.mode === "observe") return n("observed") ? `지난 7일 동안 ${n("observed")}번 했을 거예요` : "지난 7일 동안 할 일이 없었어요";
  const done = n("ok") + n("running") + n("waiting_approval");
  return r.mode === "on" && done ? `지난 7일 동안 ${done}번 했어요` : "";
}

function Rules({ data }: { data: OpsOverview }) {
  const { openModal } = useApp();
  return (
    <div className="flex flex-col gap-4">
      {GROUPS.map(([g, title, sub]) => {
        const rules = data.rules.filter((r) => r.group === g);
        if (!rules.length) return null;
        return (
          <Card key={g}>
            <CardHeader title={title} sub={sub} />
            {rules.map((r) => (
              <button
                key={r.key}
                type="button"
                className="w-full flex items-center gap-4 px-5 py-3.5 border-b border-line last:border-b-0 text-left hover:bg-hover transition-colors"
                onClick={() => openModal((close) => <RuleModal ruleKey={r.key} onClose={close} />, "sm")}
              >
                <span className="flex-1 min-w-0">
                  <span className="block font-semibold text-[14px]">{r.title}</span>
                  <span className="block text-[12.5px] text-muted mt-0.5">{[r.summary, week(r)].filter(Boolean).join(" · ")}</span>
                </span>
                <Dot tone={MODES[r.mode].tone}>{MODES[r.mode].label}</Dot>
                <Icon name="chev" className="size-4 text-faint -rotate-90 flex-none" />
              </button>
            ))}
          </Card>
        );
      })}
    </div>
  );
}

const MODE_HINT: Record<OpsMode, string> = {
  off: "아무것도 하지 않아요.",
  observe: "하지는 않고, 했을 일만 기록해요.",
  on: "조건이 맞으면 바로 해요.",
};

function RuleModal({ ruleKey, onClose }: { ruleKey: string; onClose: () => void }) {
  const { can, toast, withSudo, refresh } = useApp();
  const { data } = useApi<OpsOverview>("/ops/rules");
  const recent = useApi<OpsActions>(`/ops/actions?limit=3&rule=${ruleKey}`);
  const rule = data?.rules.find((r) => r.key === ruleKey);
  const [mode, setMode] = useState<OpsMode | null>(null);
  const [vals, setVals] = useState<Record<string, string>>({});
  const [agreed, setAgreed] = useState(false);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    if (rule && mode === null) {
      setMode(rule.mode);
      setVals(Object.fromEntries(rule.params.map((p) => [p.key, String(p.value)])));
    }
  }, [rule, mode]);
  if (!rule || mode === null)
    return (
      <ModalBody className="pt-5">
        <Loading />
      </ModalBody>
    );
  const edit = can("admin");
  const turningOn = mode === "on" && rule.mode !== "on";
  const bad = rule.params.find((p) => !/^\d+$/.test(vals[p.key]) || +vals[p.key] < p.min || +vals[p.key] > p.max);
  const mustAgree = turningOn && !!rule.warning;
  const put = async () => {
    setBusy(true);
    try {
      await api.put(`/ops/rules/${rule.key}`, { mode, params: Object.fromEntries(rule.params.map((p) => [p.key, +vals[p.key]])) });
      toast("규칙을 저장했어요");
      refresh();
      onClose();
    } finally {
      setBusy(false);
    }
  };
  const save = () => (turningOn && rule.sudo ? withSudo(`“${rule.title}” 켜기`, put) : put().catch((e) => toast(errMsg(e), "error")));

  return (
    <>
      <ModalHead title={rule.title} sub={rule.desc} onClose={onClose} />
      <ModalBody>
        <div className="flex flex-col items-start gap-1.5">
          {edit ? <Seg options={rule.modes.map((v) => ({ value: v, label: MODES[v].label }))} value={mode} onChange={setMode} /> : <Dot tone={MODES[mode].tone}>{MODES[mode].label}</Dot>}
          <Hint>{rule.group === "notify" && mode === "on" ? "문제가 생기면 바로 알려요." : MODE_HINT[mode]}</Hint>
        </div>
        {rule.params.length > 0 && (
          <div className={cx("grid gap-3", rule.params.length > 1 && "sm:grid-cols-2")}>
            {rule.params.map((p) => (
              <Field key={p.key} label={p.label} htmlFor={`ops-${p.key}`} hint={`${p.min}~${p.max}${p.unit} · 처음 값 ${p.default}${p.unit}`}>
                <span className="flex items-center gap-2">
                  <Input id={`ops-${p.key}`} inputMode="numeric" className="max-w-[96px]" disabled={!edit} value={vals[p.key] ?? ""} onChange={(e) => setVals({ ...vals, [p.key]: e.target.value.trim() })} />
                  <span className="text-[13px] text-muted">{p.unit}</span>
                </span>
              </Field>
            ))}
          </div>
        )}
        {rule.jobs && mode !== "off" && (
          <div className="text-[13px]">
            <b className="font-semibold">적용되는 작업 {rule.jobs.length}개</b>
            <p className="m-0 mt-1 text-muted">
              {rule.jobs.length ? rule.jobs.map((j) => `${j.name}${j.protected ? "(승인 필요)" : ""}`).join(", ") : "작업 편집에서 “실패 시 되돌리기”를 켠 작업이 없어요."}
            </p>
          </div>
        )}
        {mustAgree && <Check checked={agreed} onChange={setAgreed} title={rule.warning} desc="읽고 이해했어요." />}
        {(recent.data?.items.length ?? 0) > 0 && (
          <div>
            <b className="block text-[13px] font-semibold mb-1.5">최근 결과</b>
            <ul className="m-0 p-0 list-none flex flex-col gap-2">
              {recent.data!.items.map((a) => (
                <li key={a.id} className="flex items-start justify-between gap-3 text-[12.5px]">
                  <span className="min-w-0">
                    {a.event?.title ?? "지워진 이벤트"}
                    <span className="block text-muted">{[since(a.createdAt), a.reason].filter(Boolean).join(" · ")}</span>
                  </span>
                  <Dot tone={STATES[a.state].tone}>{STATES[a.state].label}</Dot>
                </li>
              ))}
            </ul>
          </div>
        )}
        {!edit && <Hint>규칙은 Owner만 바꿀 수 있어요.</Hint>}
      </ModalBody>
      <ModalFoot>
        <Button onClick={onClose}>{edit ? "취소" : "닫기"}</Button>
        {edit && (
          <Button variant="primary" disabled={busy || !!bad || (mustAgree && !agreed)} onClick={save}>
            저장
          </Button>
        )}
      </ModalFoot>
    </>
  );
}

function History({ withActs }: { withActs: boolean }) {
  const { openModal } = useApp();
  const { openLog } = useRun();
  const [group, setGroup] = useState<"all" | "act" | "notify">("all");
  const [limit, setLimit] = useState(50);
  const { data } = useApi<OpsActions>(`/ops/actions?limit=${limit}${group === "all" ? "" : `&group=${group}`}`, 15000);
  if (!data) return <Loading />;
  return (
    <Card>
      <CardHeader title="기록" sub="줄을 누르면 왜 그렇게 했는지 볼 수 있어요">
        {withActs && (
          <Seg
            options={[
              { value: "all", label: "전체" },
              { value: "act", label: "대신 한 일" },
              { value: "notify", label: "알림" },
            ]}
            value={group}
            onChange={setGroup}
          />
        )}
      </CardHeader>
      {data.items.length === 0 ? (
        <Empty>아직 기록이 없어요. 문제가 생기면 여기에 남아요.</Empty>
      ) : (
        <TableWrap>
          <table className="tbl">
            <thead>
              <tr>
                <th className="w-[100px]">시간</th>
                <th>무엇이</th>
                <th>한 일</th>
                <th className="w-[110px]">결과</th>
              </tr>
            </thead>
            <tbody>
              {data.items.map((a) => (
                <tr key={a.id} className="click" onClick={() => openModal((c) => <ActionModal a={a} onClose={c} />)}>
                  <td className="text-muted" title={stamp(a.createdAt)}>
                    {since(a.createdAt)}
                  </td>
                  <td>
                    <span className="font-medium">{a.event?.title ?? "지워진 이벤트"}</span>
                    {a.event && <span className="block text-[12px] text-faint">{a.event.text}</span>}
                  </td>
                  <td>
                    {a.state === "skipped" ? `${did(a)} · 안 함` : a.state === "observed" ? `${did(a)} · 관찰` : did(a)}
                    {a.runNo && (
                      <button
                        type="button"
                        className="ml-1.5 font-mono text-[12.5px] text-accent hover:underline"
                        onClick={(e) => {
                          e.stopPropagation();
                          openLog(a.runNo!);
                        }}
                      >
                        #{a.runNo}
                      </button>
                    )}
                    {a.reason && <span className="block text-[12px] text-faint">{a.reason}</span>}
                  </td>
                  <td>
                    <Dot tone={STATES[a.state].tone} pulse={STATES[a.state].pulse}>
                      {STATES[a.state].label}
                    </Dot>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </TableWrap>
      )}
      {data.more && limit < 200 && (
        <div className="flex justify-center py-3">
          <Button size="sm" variant="ghost" onClick={() => setLimit(limit + 50)}>
            더 보기
          </Button>
        </div>
      )}
    </Card>
  );
}

/** Why it did, or didn't: the conditions it looked at, one by one. */
function ActionModal({ a, onClose }: { a: OpsActionRow; onClose: () => void }) {
  const { can, runAction } = useApp();
  const { openLog } = useRun();
  const e = a.event;
  const muted = !!e?.mutedUntil && e.mutedUntil > Date.now() / 1000;
  return (
    <>
      <ModalHead title={e?.title ?? "지워진 이벤트"} sub={e?.text} onClose={onClose} />
      <ModalBody>
        <div className="flex items-center justify-between gap-3">
          <span className="text-[13.5px] font-medium">{did(a)}</span>
          <Dot tone={STATES[a.state].tone}>{STATES[a.state].label}</Dot>
        </div>
        {a.reason && <p className="m-0 text-[13px] text-muted">{a.reason}</p>}
        {e && <EventCard id={e.id} onClose={onClose} />}
        {a.checks.length > 0 && (
          <ul className="m-0 p-0 list-none flex flex-col gap-2" aria-label="확인한 조건">
            {a.checks.map((c) => (
              <li key={c.label} className="flex gap-2 text-[13px]">
                <Icon name={c.ok === true ? "check" : c.ok === false ? "x" : "alert"} className={`size-4 flex-none mt-px ${c.ok === true ? "text-ok" : c.ok === false ? "text-bad" : "text-warn"}`} />
                <span className="min-w-0">
                  {c.label}
                  {c.note && <span className="block text-[12px] text-muted">{c.note}</span>}
                </span>
              </li>
            ))}
          </ul>
        )}
        <div className="flex items-center gap-2 flex-wrap text-[12.5px] text-muted">
          <span>{stamp(a.createdAt)}</span>
          {e && e.state === "resolved" && <Chip tone="ok">지금은 해결됐어요</Chip>}
          {muted && <Chip>알림 꺼 둠</Chip>}
        </div>
      </ModalBody>
      <ModalFoot>
        {e && can("ops") && (e.state !== "resolved" || muted) && (
          <Button
            variant="ghost"
            onClick={async () => {
              if (await runAction(() => api.post(`/ops/events/${e.id}/mute`, { on: !muted }), muted ? "다시 알려 드릴게요" : "하루 동안 이 문제는 알리지 않을게요")) onClose();
            }}
          >
            {muted ? "다시 알리기" : "오늘은 그만 알리기"}
          </Button>
        )}
        {(a.runNo ?? e?.runNo) && <Button onClick={() => openLog((a.runNo ?? e?.runNo)!)}>실행 로그</Button>}
        <Button onClick={onClose}>닫기</Button>
      </ModalFoot>
    </>
  );
}
