import { upModeText } from "../components/ComposeServices";
import type { OpsMode, Run } from "./types";
import { useApi } from "./app";
import { useRun } from "../modals/RunModals";

/** Is the rule behind a job's 실패 시 되돌리기 on at all? In words, for wherever that switch is shown. */
export function useRollbackRule() {
  const { data } = useApi<{ rollback: OpsMode; paused: boolean }>("/ops/modes");
  const mode = data?.rollback;
  const works = mode === "on" && !data?.paused;
  return {
    /** Added after "실패 시 되돌리기" in one-line summaries. */
    suffix: !data || works ? "" : data.paused && mode === "on" ? "(지금은 멈춤)" : mode === "observe" ? "(관찰 중)" : "(전체 규칙 꺼짐)",
    desc: (isProtected: boolean) => {
      const what = isProtected
        ? "배포 단계에서 실패하면 마지막으로 성공한 버전으로 되돌릴지 승인을 요청해요."
        : "배포 단계에서 실패하면 마지막으로 성공한 버전을 다시 배포해요. 파일이나 .env가 바뀌었으면 승인을 받아요.";
      const now = !data || works ? "" : data.paused && mode === "on" ? " 지금은 자동 대응이 멈춰 있어요." : mode === "observe" ? " 지금은 전체 규칙이 관찰 상태라, 되돌리지 않고 기록만 해요." : " 지금은 전체 규칙이 꺼져 있어서 되돌리지 않아요.";
      return `${what}${now} 이미지 버전만 되돌려요. DB 변경은 되돌리지 못해요.`;
    },
  };
}

/** What started a run. "#185 실패" in a rule's words opens that run. */
export function RunTrigger({ run }: { run: Run }) {
  const { openLog } = useRun();
  const m = run.origin === "retry" || run.origin === "rollback" ? /^(.*)#(\d+)(.*)$/.exec(run.trigger) : null;
  const down = (run.upMode === "down" || run.upMode === "some") && <span className="block text-[11.5px] text-warn">{upModeText(run.upMode, run.downServices)}</span>;
  if (!m)
    return (
      <>
        {run.trigger}
        {down}
      </>
    );
  return (
    <>
      {m[1]}
      <button
        type="button"
        className="text-accent hover:underline"
        onClick={(e) => {
          e.stopPropagation();
          openLog(Number(m[2]));
        }}
      >
        #{m[2]}
      </button>
      {m[3]}
      {down}
    </>
  );
}
