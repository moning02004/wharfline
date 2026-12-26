import { useRef, useState } from "react";
import { api } from "../lib/api";
import { useApp } from "../lib/app";
import type { EnvSet, EnvValues } from "../lib/types";
import { ModalBody, ModalFoot, ModalHead } from "../components/Modal";
import { Button, Chip, Hint, Input, cx } from "../components/ui";
import { openEnvWorkspace } from "./EnvWorkspace";

const KEY_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;

/**
 * Change a .env set without seeing its values (Operator): give a variable a new value, add one, or remove one.
 * Only those are sent; the server leaves every other value as it is.
 */
export function EnvPatchModal({ env, onClose }: { env: EnvSet; onClose: () => void }) {
  const { withSudo, toast, refresh } = useApp();
  const [put, setPut] = useState<Record<string, string>>({}); // saved variables given a new value
  const [gone, setGone] = useState<string[]>([]);
  const [added, setAdded] = useState<{ id: number; key: string; value: string }[]>([]);
  const [busy, setBusy] = useState(false);
  const seq = useRef(0);

  const names = env.vars.map((v) => v.key);
  const fresh = added.filter((a) => a.key.trim() || a.value);
  const keys = fresh.map((a) => a.key.trim());
  const bad = keys.find((k) => !KEY_RE.test(k));
  const dup = keys.find((k, i) => names.includes(k) || keys.indexOf(k) !== i);
  const n = Object.keys(put).length + gone.length + fresh.length;
  const problem =
    bad !== undefined
      ? `"${bad || "(빈 이름)"}"은(는) 변수 이름으로 쓸 수 없어요. 영문, 숫자, _만 쓰고 숫자로 시작하지 않게 해 주세요.`
      : dup
        ? `${dup}은(는) 이미 있어요. 위 목록에서 값을 바꿔 주세요.`
        : names.length - gone.length + fresh.length < 1
          ? "변수가 하나는 남아 있어야 해요."
          : "";

  const without = (k: string) => {
    const { [k]: _, ...rest } = put;
    return rest;
  };
  const edit = (id: number, x: { key?: string; value?: string }) => setAdded(added.map((a) => (a.id === id ? { ...a, ...x } : a)));

  const save = () =>
    withSudo("환경 변수 바꾸기", async () => {
      setBusy(true);
      try {
        const set = [...Object.entries(put), ...fresh.map((a) => [a.key.trim(), a.value])];
        const r = await api.patch<EnvSet>(`/envs/${env.id}`, { set, remove: gone });
        onClose();
        refresh();
        toast(`${env.name} v${r.ver}으로 저장했어요. 다음 배포부터 들어가요.`);
      } finally {
        setBusy(false);
      }
    });

  return (
    <>
      <ModalHead title="환경 변수 바꾸기" sub={`${env.name} · 지금 v${env.ver}`} onClose={onClose} />
      <ModalBody>
        <Hint>저장된 값은 보이지 않아요. 새 값을 넣은 변수만 바뀌고 나머지는 그대로예요.</Hint>
        <div className="rounded-xl border border-line overflow-hidden">
          <div className="max-h-[360px] overflow-y-auto scroll-soft">
            {names.map((k) => {
              const off = gone.includes(k);
              const on = k in put;
              return (
                <div key={k} className="grid grid-cols-[minmax(110px,38%)_minmax(0,1fr)_auto] items-center gap-3 px-3.5 py-1.5 min-h-[44px] border-b border-line last:border-b-0 text-[12.5px]">
                  <span className={cx("font-mono truncate", off && "line-through text-faint")} title={k}>
                    {k}
                  </span>
                  {on ? (
                    <Input mono autoFocus aria-label={`${k} 새 값`} placeholder="새 값 (비우면 빈 값)" value={put[k]} onChange={(e) => setPut({ ...put, [k]: e.target.value })} />
                  ) : off ? (
                    <span>
                      <Chip tone="bad">지움</Chip>
                    </span>
                  ) : (
                    <span className="font-mono text-faint tracking-[.05em]">••••••••••••</span>
                  )}
                  <span className="flex gap-1">
                    {on || off ? (
                      <Button size="sm" variant="ghost" onClick={() => (setPut(without(k)), setGone(gone.filter((x) => x !== k)))}>
                        그대로 두기
                      </Button>
                    ) : (
                      <>
                        <Button size="sm" variant="ghost" aria-label={`${k} 새 값 넣기`} onClick={() => setPut({ ...put, [k]: "" })}>
                          새 값
                        </Button>
                        <Button size="sm" variant="ghost" iconOnly icon="trash" aria-label={`${k} 지우기`} title="지우기" onClick={() => setGone([...gone, k])} />
                      </>
                    )}
                  </span>
                </div>
              );
            })}
          </div>
        </div>
        {added.map((a) => (
          <div key={a.id} className="grid grid-cols-[minmax(110px,38%)_minmax(0,1fr)_auto] items-center gap-2">
            <Input mono aria-label="새 변수 이름" placeholder="NEW_KEY" value={a.key} onChange={(e) => edit(a.id, { key: e.target.value })} />
            <Input mono aria-label="새 변수 값" placeholder="값" value={a.value} onChange={(e) => edit(a.id, { value: e.target.value })} />
            <Button size="sm" variant="ghost" iconOnly icon="x" aria-label="새 변수 빼기" onClick={() => setAdded(added.filter((x) => x.id !== a.id))} />
          </div>
        ))}
        <div>
          <Button size="sm" icon="plus" onClick={() => setAdded([...added, { id: ++seq.current, key: "", value: "" }])}>
            변수 더하기
          </Button>
        </div>
        {env.usedBy.length > 0 && <Hint>쓰는 작업: {env.usedBy.join(", ")}</Hint>}
      </ModalBody>
      <ModalFoot between>
        <span className={cx("text-[12.5px]", problem ? "text-bad" : "text-muted")}>{problem || (n ? `${n}개 바뀜` : "바뀐 내용이 없어요")}</span>
        <span className="flex gap-2 flex-none">
          <Button onClick={onClose}>취소</Button>
          <Button variant="primary" disabled={!n || !!problem || busy} onClick={save}>
            {busy ? "저장 중…" : `저장 · v${env.ver + 1}`}
          </Button>
        </span>
      </ModalFoot>
    </>
  );
}

/**
 * Open a saved set the way this member may change it: the full editor for those who may see values (after the
 * password re-check), the blind one for those who may only put new values in, a short note for everyone else.
 */
export function useEditEnv() {
  const { withSudo, openModal, toast, can, refresh } = useApp();
  return (env: EnvSet, opts?: { always?: boolean; before?: () => void }) => {
    if (!can("env")) {
      if (!env.canEdit)
        return toast(can("env_write") ? "내가 볼 수 없는 작업도 함께 쓰는 세트라 고칠 수 없어요" : "환경 변수를 바꿀 권한이 없어요");
      opts?.before?.();
      return openModal((c) => <EnvPatchModal env={env} onClose={c} />, "md");
    }
    withSudo("환경 변수 보기·수정", async () => {
      const r = await api.get<EnvValues>(`/envs/${env.id}/values?purpose=edit`);
      opts?.before?.();
      openEnvWorkspace(env, r, { openModal, withSudo, toast, refresh });
    }, { always: opts?.always });
  };
}
