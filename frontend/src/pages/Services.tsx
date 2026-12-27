import { Fragment } from "react";
import { Link, useNavigate } from "react-router-dom";
import { Icon } from "../components/Icon";
import { NextStep } from "../components/NextStep";
import { Term } from "../components/Term";
import { Button, Card, Chip, Loading, PageHeader, cx } from "../components/ui";
import { api, errMsg } from "../lib/api";
import { useApi, useApp } from "../lib/app";
import { since, stamp } from "../lib/time";
import type { Job, Promotion, Service, ServiceEnv, Status } from "../lib/types";
import { useRun } from "../modals/RunModals";
import { DeployState } from "./Jobs";

/** /services — each service once, its environments side by side, and a button that takes a checked version on to the next one. */
export function Services() {
  const { data } = useApi<Service[]>("/services");
  const { can } = useApp();
  const nav = useNavigate();
  if (!data) return <Loading />;
  const many = data.filter((s) => s.envs.length > 1);
  const single = data.filter((s) => s.envs.length === 1);
  return (
    <>
      <PageHeader
        title="서비스"
        desc={
          <>
            같은 서비스를 배포하는 작업을 한 줄로 모았어요. 어느 <Term k="staging">환경</Term>에 어떤 버전이 떠 있는지 보고, 확인한 버전을 다음 환경으로 <Term k="promote">올릴</Term> 수 있어요.
          </>
        }
      />
      {!data.length && (
        <Card>
          <NextStep
            title="아직 서비스가 없어요"
            action={
              can("job_create") && (
                <Button variant="primary" icon="plus" onClick={() => nav("/jobs/new?guide=1")}>
                  첫 배포 작업 만들기
                </Button>
              )
            }
          >
            배포 작업을 만들면 여기에 서비스가 저절로 생겨요.
          </NextStep>
        </Card>
      )}
      {many.map((s) => (
        <ServiceRow key={s.envs[0].jobId} s={s} />
      ))}
      {single.length > 0 && (
        <Card>
          <div className="px-5 py-3.5 border-b border-line">
            <h2 className="m-0 text-[14.5px] font-bold">환경이 하나뿐인 서비스</h2>
            <p className="mt-0.5 text-[12px] text-muted">같은 이미지를 쓰는 작업을 하나 더 만들고 이름에 staging이나 production을 넣으면, 위처럼 나란히 보여요.</p>
          </div>
          {single.map((s) => (
            <div key={s.envs[0].jobId} className="flex items-center gap-3 px-5 py-2.5 border-b border-line last:border-b-0 text-[13px] flex-wrap">
              <Link to={`/jobs/${encodeURIComponent(s.envs[0].jobId)}`} className="font-medium text-fg hover:underline min-w-[180px]">
                {s.name}
              </Link>
              <Chip>{s.envs[0].label}</Chip>
              <Versions e={s.envs[0]} />
              <span className="ml-auto">
                <DeployState status={s.envs[0].status} />
              </span>
            </div>
          ))}
        </Card>
      )}
    </>
  );
}

function Versions({ e, big }: { e: ServiceEnv; big?: boolean }) {
  if (!e.versions.length) return <span className="text-muted text-[12.5px]">이미지 없이 배포해요</span>;
  return (
    <span className="flex flex-col gap-0.5 min-w-0">
      {e.versions.map((v) => (
        <span key={v.name} className="truncate">
          {e.versions.length > 1 && <span className="text-muted text-[12px]">{v.name} </span>}
          <span className={cx("font-mono", big && e.versions.length === 1 ? "text-[20px] font-bold tracking-[-0.02em]" : "text-[13px] font-semibold")}>{v.tag ?? "-"}</span>
        </span>
      ))}
    </span>
  );
}

function ServiceRow({ s }: { s: Service }) {
  return (
    <Card>
      <div className="flex items-baseline gap-2.5 px-5 py-3.5 border-b border-line flex-wrap">
        <h2 className="m-0 text-[15px] font-bold">{s.name}</h2>
        {s.image && <span className="font-mono text-[12px] text-muted break-all">{s.image}</span>}
      </div>
      <div className="flex max-lg:flex-col items-stretch gap-3 p-4">
        {s.envs.map((e, i) => {
          const up = s.promotions.find((p) => p.to === e.jobId && p.from === s.envs[i - 1]?.jobId);
          return (
            <Fragment key={e.jobId}>
              {i > 0 && <Between up={up} env={e} />}
              <div className="flex-1 min-w-0 rounded-xl border border-line px-4 py-3 flex flex-col gap-1.5">
                <span className="flex items-center gap-2">
                  <span className="text-[12.5px] font-semibold text-muted">{e.label}</span>
                  {e.protected && (
                    <Chip tone="warn" icon="lock">
                      승인 필요
                    </Chip>
                  )}
                </span>
                <Versions e={e} big />
                <span className="flex items-center gap-2 text-[12px] text-muted flex-wrap">
                  <DeployState status={e.status} />
                  {e.status !== "warn" && <span title={stamp(e.at)}>{since(e.at, e.time)}</span>}
                </span>
                <Link to={`/jobs/${encodeURIComponent(e.jobId)}`} className="text-[12.5px] text-muted hover:text-fg hover:underline truncate">
                  {e.job}
                </Link>
              </div>
            </Fragment>
          );
        })}
      </div>
    </Card>
  );
}

/** A deploy already on its way there: taking a version on now would only ask twice. */
const ON_ITS_WAY: Partial<Record<Status, string>> = { approval: "배포가 승인을 기다리고 있어요", queued: "배포가 차례를 기다리고 있어요", run: "배포하고 있어요" };

/** Between two environments: the button, or why there is nothing to take on. */
function Between({ up, env }: { up?: Promotion; env: ServiceEnv }) {
  const { can, toast } = useApp();
  const { confirm } = useRun();
  const go = async () => {
    if (!up?.ok) return;
    try {
      const job = (await api.get<Job[]>("/jobs")).find((j) => j.id === up.to);
      if (job) confirm(job, { tag: up.tag, extraTags: up.extraTags, promote: { label: up.label, from: up.fromEnv, to: up.toEnv } });
    } catch (e) {
      toast(errMsg(e), "error");
    }
  };
  return (
    <div className="lg:w-[210px] flex-none flex flex-col items-center justify-center gap-1.5 text-center">
      <Icon name="arrow" className="size-4 text-faint max-lg:rotate-90" />
      {up?.ok && ON_ITS_WAY[env.status] ? (
        <span className="text-[12px] text-muted break-keep">
          {env.label} {ON_ITS_WAY[env.status]}
        </span>
      ) : up?.ok ? (
        <>
          <span className="text-[12px] text-muted break-keep">
            {up.fromEnv}에서 확인한 <b className="font-mono font-semibold text-fg">{up.label}</b>
          </span>
          {can("run") && (
            <Button size="sm" variant="primary" icon={env.protected && !can("run_protected") ? "lock" : undefined} onClick={go}>
              {env.label}에 올리기{env.protected && !can("run_protected") ? " 요청" : ""}
            </Button>
          )}
        </>
      ) : (
        <span className="text-[12px] text-muted break-keep">{up?.why}</span>
      )}
    </div>
  );
}
