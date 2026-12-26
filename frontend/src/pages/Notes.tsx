import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { Card, CardHeader, PageHeader } from "../components/ui";

const L = ({ to, children }: { to: string; children: ReactNode }) => (
  <Link to={to} className="link text-fg">
    {children}
  </Link>
);

const Code = ({ children }: { children: ReactNode }) => <span className="font-mono text-fg">{children}</span>;

const FLOW: [string, ReactNode][] = [
  ["플레이북", <>Git 주소, 브랜치, 플레이북 경로(예: <Code>deploy/app.yml</Code>). 또는 기본 플레이북.</>],
  ["대상", <><L to="/inventory">인벤토리</L>와 보낼 그룹(web, worker…).</>],
  ["이미지 (선택)", <><Code>postgres:15</Code>, <Code>ghcr.io/acme/api:v1.2</Code>처럼 적어요. 버전은 실행할 때 바꿀 수 있어요.</>],
  ["환경 변수 (선택)", <><Code>.env</Code>를 붙여넣거나 저장해 둔 <L to="/envs">환경 변수</L> 세트를 골라요.</>],
];

const VARS: [string, ReactNode][] = [
  ["image", <><Code>docker.io/library/postgres</Code> · 태그 없는 이미지 주소</>],
  ["image_tag", <><Code>15</Code> · 이번에 배포할 버전</>],
  ["image_ref", <><Code>docker.io/library/postgres:15</Code> · 주소와 버전을 합친 것</>],
  ["env_file", <>대상 서버의 <Code>/srv/wharfline/&lt;app_name&gt;/.env</Code></>],
  ["app_name", <>작업 이름을 바꾼 것, 예: <Code>api-server-production</Code></>],
];

function NoteList({ title, items, no }: { title: string; items: [ReactNode, ReactNode][]; no?: boolean }) {
  return (
    <Card>
      <CardHeader title={title} />
      <div className="p-5">
        <ul className="m-0 pl-[18px] flex flex-col gap-2.5 text-muted marker:text-faint">
          {items.map(([b, rest], i) => (
            <li key={i} className="max-w-[70ch]">
              <b className={no ? "font-semibold text-bad" : "font-semibold text-fg"}>{b}</b> · {rest}
            </li>
          ))}
        </ul>
      </div>
    </Card>
  );
}

export default function Notes() {
  return (
    <>
      <PageHeader title="설계 노트" desc="요청한 기능이 화면 어디에 있는지, 제가 더한 것과 일부러 뺀 것을 정리했어요." />
      <Card>
        <CardHeader title="배포 흐름" sub="배포 작업 하나를 한 화면에서 만들어요. 미리 등록해 둘 것은 서버(인벤토리)와 키뿐이에요." />
        <div className="p-5 flex flex-col gap-5">
          <ol className="m-0 p-0 list-none grid grid-cols-[minmax(0,1fr)] sm:grid-cols-2 xl:grid-cols-4 gap-3">
            {FLOW.map(([t, d], i) => (
              <li key={t} className="rounded-lg border border-line bg-surface-2 p-4 min-w-0">
                <div className="flex items-center gap-2 mb-1">
                  <span className="grid place-items-center size-5 rounded-full bg-accent-soft text-accent text-[11px] font-semibold tabular-nums">{i + 1}</span>
                  <b className="font-semibold">{t}</b>
                </div>
                <div className="text-muted text-[13px]">{d}</div>
              </li>
            ))}
          </ol>
          <ul className="m-0 pl-[18px] flex flex-col gap-2.5 text-muted marker:text-faint">
            <li className="max-w-[80ch]">
              <b className="font-semibold text-fg">저절로 등록돼요</b> · 작업에 넣은 Git 주소는 <L to="/repos">플레이북 레포</L>에, 이미지는 <L to="/registries">이미지 목록</L>에 들어가요. 같은 주소와 브랜치의 레포, 같은 이미지는 다시 써요.
            </li>
            <li className="max-w-[80ch]">
              <b className="font-semibold text-fg">기본 플레이북</b> · 플레이북이 없으면 Wharfline 기본 플레이북 <Code>container.yml</Code>을 골라요. 이미지 하나를 <Code>.env</Code>와 함께 컨테이너로 띄워요. 이때는 이미지가 꼭 있어야 해요.
            </li>
            <li className="max-w-[80ch]">
              <b className="font-semibold text-fg">플레이북이 받는 변수</b> · 이것만 넘기고, 실행 로그에도 그대로 보여요. 이미지나 환경 변수가 없는 작업이면 해당 변수는 빠져요.
            </li>
          </ul>
          <div className="rounded-lg border border-line overflow-hidden">
            <table className="tbl">
              <tbody>
                {VARS.map(([k, v]) => (
                  <tr key={k}>
                    <td className="font-mono w-[120px]">{k}</td>
                    <td className="text-muted !whitespace-normal">{v}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      </Card>
      <div className="grid grid-cols-[minmax(0,1fr)] lg:grid-cols-2 gap-4">
        <NoteList
          title="요청한 기능"
          items={[
            ["SSH 키 저장소", <><L to="/keys">키 저장소</L>. ED25519 키 생성과 기존 키 가져오기.</>],
            ["인벤토리", <><L to="/inventory">인벤토리</L>. 서버 묶음별로 IP, 포트, 사용자, 키, 그룹 지정.</>],
            ["배포할 것 고르기", <>배포 작업에 <span className="font-mono">postgres:15</span>처럼 이미지를 적고, 실행할 때 버전을 아는 태그 중에서 고르거나 직접 적어요. 비공개 이미지는 <L to="/registries">이미지 레지스트리</L>(GitHub, GitLab, Gitea)에 토큰을 넣어 두면 호스트로 알아서 찾아요.</>],
            ["플레이북으로 배포", <>모든 작업은 Ansible 플레이북을 실행해요. 작업마다 Git 주소와 플레이북 경로를 적거나, 플레이북이 없으면 Wharfline 기본 플레이북(container.yml)을 골라요.</>],
            [".env 업로드·붙여넣기", <>배포 작업 만들기와 <L to="/envs">환경 변수</L>.</>],
            ["실행 로그 모달", "아무 작업에서 \"실행\"을 눌러 보세요. 로그는 서버에서 실시간으로 스트리밍돼요."],
            ["로그인과 2단계 인증", <>왼쪽 아래 로그아웃 버튼, <L to="/security">보안</L>.</>],
            ["로그인 이력과 활동 기록", <L to="/activity">활동 기록</L>],
            ["비밀번호 재확인 후 5분 열람", "환경 변수에서 \"값 보기\". 상단에 남은 시간이 보여요."],
            ["되돌리기", "배포 작업 카드의 \"되돌리기\"로 이전 이미지 태그를 다시 배포하고, 환경 변수는 \"기록\"에서 이전 버전으로 되돌려요. 되돌려도 기록은 지워지지 않아요."],
            ["환경 변수 추가·수정·삭제", "환경 변수에서 \"편집\". 목록이나 .env 텍스트로 고치고, 저장하면 버전이 올라가요."],
          ]}
        />
        <NoteList
          title="제가 더한 것"
          items={[
            ["단계별 매뉴얼", "새 배포 작업의 제목 옆 (i) 버튼을 누르면 지금 단계에 맞는 매뉴얼이 보여요. 서버 준비, 토큰 발급, 플레이북 변수 등을 복사해서 바로 쓸 수 있어요."],
            ["비밀 값 봉투 암호화", "환경 변수, SSH 비공개 키, 토큰을 레코드마다 새 데이터 키로 암호화해요. 마스터 키는 DB 밖의 키 파일에 둬요."],
            ["역할 기반 권한", "Owner, Admin, Operator, Deployer, Viewer. 역할은 할 수 있는 일을 정하고, production 작업은 승인 필요."],
            ["그룹별 메뉴와 빌드", <><L to="/members">멤버와 권한</L>에서 Owner가 그룹을 만들고 그룹마다 보일 메뉴와 빌드 레포를 정해요. 멤버는 속한 그룹들의 권한을 합쳐서 받고, 빌드 목록은 서버에서 걸러서 내려줘요. 숨긴 메뉴는 아직 화면에서만 막혀요(서버 API도 같이 막아야 해요).</>],
            ["호스트 키 고정", "처음 접속 때 지문을 저장하고, 바뀌면 배포를 막아요."],
            ["그룹 단위 배포", "인벤토리 서버에 그룹(web, worker…)을 붙이고, 작업마다 보낼 그룹을 골라요. 실행 확인 창에서 이번 실행만 대상을 바꿀 수도 있어요."],
            ["실행 전 확인", "\"배포하시겠습니까?\" 창에서 레포, 커밋, 대상 서버 IP를 한 번 보여주고 실행해요. 보호된 작업은 Operator나 Deployer가 실행할 때 승인이 필요해요."],
            ["동시 실행 한도와 실패 시 롤백", "같은 작업의 배포는 하나씩 차례로, 전체는 WHARFLINE_RUN_CAPACITY개까지 동시에."],
            ["로그 속 비밀 값 가리기", ".env 값이 로그에 찍히면 저장 전에 ••••로 바꿔요."],
            ["해시 체인 활동 기록", "관리자도 기록을 몰래 지울 수 없게."],
            ["로그인 보호", "실패 잠금, IP 허용 목록, 세션 만료, 기기별 로그아웃, 복구 코드, 패스키."],
            ["Webhook 자동 배포", "서명(HMAC)을 검증한 push만 받아요."],
          ]}
        />
        <NoteList
          no
          title="일부러 뺀 것"
          items={[
            ["웹 터미널, 임의 명령 실행 칸", "계정 하나가 털리면 서버 전체가 넘어가요. 플레이북만 돌리고, 플레이북에 넘기는 변수도 정해져 있어요."],
            ["서버에서 이미지 빌드", "Wharfline 서버는 이미지를 만들지 않아요. 이미지는 CI에서 만들어 레지스트리에 올린 것만 써요."],
            ["비공개 키 다시 보기·내려받기", "요청하신 \"비밀번호로 열람\"은 .env 값에만 적용했어요. 비공개 키는 저장 후 누구도 꺼낼 수 없어요."],
            ["root 접속", "SSH 사용자로 root를 지정하면 저장을 막고, 제한된 deploy 계정을 쓰도록 안내해요."],
            ["2단계 인증 끄기", "정책이 켜져 있으면 개인이 끌 수 없어요."],
          ]}
        />
        <Card>
          <CardHeader title="서버 쪽에서 지킬 것 (화면에 안 보이는 부분)" />
          <div className="p-5">
            <ul className="m-0 pl-[18px] flex flex-col gap-2.5 text-muted marker:text-faint">
              <li>비밀 값은 봉투 암호화(AES-256-GCM)로 저장하고, 마스터 키는 DB가 아닌 Docker secret 파일에 둬요. (구현됨)</li>
              <li>비밀번호는 bcrypt로 해시하고, 2단계 인증(TOTP) 비밀값은 봉투 암호화, 복구 코드는 해시로 저장해요. (구현됨)</li>
              <li>세션은 브라우저마다 따로, 쿠키는 HttpOnly·SameSite=Lax(HTTPS면 Secure). 웹훅을 뺀 모든 변경 요청에 X-Requested-With 헤더가 있어야 해요. (구현됨)</li>
              <li>배포 실행기는 웹 서버와 분리된 워커 프로세스에서 돌리고, 키는 실행 중 메모리에만 풀어요.</li>
              <li>대상 서버의 deploy 계정은 sudo 없이, 필요한 명령만 허용(authorized_keys의 command 제한 등).</li>
            </ul>
          </div>
        </Card>
        <Card>
          <CardHeader title="키가 털려도 서버는 지키기" sub="자세한 내용은 README의 &quot;보안 운영&quot;에 있어요." />
          <div className="p-5 flex flex-col gap-3">
            <ul className="m-0 pl-[18px] flex flex-col gap-2.5 text-muted marker:text-faint">
              <li>
                <b className="font-semibold text-fg">접속 허용 주소</b> · <L to="/keys">키 저장소</L>에 Wharfline이 나가는 IP를 넣으면 공개 키 줄에 <Code>from="…"</Code>와 포워딩 금지가 붙어요. 키가 새어도 다른 곳에서는 못 써요.
              </li>
              <li>
                <b className="font-semibold text-fg">deploy 사용자</b> · root 대신 deploy, sudo는 필요한 스크립트 하나만. docker 그룹은 root와 같아요.
              </li>
              <li>
                <b className="font-semibold text-fg">환경별 키</b> · 한 키를 여러 인벤토리가 쓰면 키 저장소와 <L to="/inventory">인벤토리</L>에 경고가 떠요.
              </li>
              <li>
                <b className="font-semibold text-fg">백업은 따로</b> · 마스터 키 백업(<Code>make key-backup</Code>)은 DB 백업과 다른 곳에 둬요.
              </li>
              <li>
                <b className="font-semibold text-fg">자동 배포</b> · 덜 중요한 작업에만 켜고, production은 운영 보호(승인)를 켜 둬요.
              </li>
            </ul>
            <div className="rounded-lg border border-line bg-surface-2 p-4 text-[13px]">
              <b className="block mb-1.5">털렸을 때 순서</b>
              <ol className="m-0 pl-[18px] flex flex-col gap-1 text-muted marker:text-faint">
                <li>서버 authorized_keys에서 공개 키부터 지우기</li>
                <li>새 키 만들어 넣고 인벤토리 바꾸기</li>
                <li>
                  <Code>make key-rotate</Code>
                </li>
                <li>웹훅 비밀값·토큰 재발급</li>
                <li>
                  <L to="/activity">활동 기록</L> 확인
                </li>
              </ol>
            </div>
          </div>
        </Card>
      </div>
      <Card>
        <CardHeader title="참고한 프로젝트" />
        <div className="p-5 grid grid-cols-[minmax(0,1fr)] md:grid-cols-3 gap-3">
          {[
            ["Semaphore UI", "키 저장소, 인벤토리, 플레이북 레포, 환경을 묶어 작업 템플릿을 만드는 구조. Ansible 방식과 실행 로그 화면."],
            ["Komodo", "서버와 배포 단위를 나눠 관리하는 방식, 레지스트리 이미지 배포, 권한 모델."],
            ["Coolify", "이미지 태그 webhook 자동 배포, 환경 변수 편집 경험, 깔끔한 대시보드."],
          ].map(([t, d]) => (
            <div key={t} className="rounded-lg border border-line bg-surface-2 p-4">
              <b className="block mb-1">{t}</b>
              <span className="text-muted">{d}</span>
            </div>
          ))}
        </div>
      </Card>
    </>
  );
}
