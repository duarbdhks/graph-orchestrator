# graph-orchestrator

## 코드 찾기

- CodeGraph MCP가 있으면 `projectPath`에 현재 checkout의 절대 경로(`git rev-parse --show-toplevel`)를 지정하고, `codegraph_explore`로 변경할 심볼의 원문과 호출 경로를 확인한다. 이름 검색에는 `codegraph_search`, 호출자와 영향 범위 확인에는 `codegraph_callers`와 `codegraph_impact`를 쓴다.
- 새 클론이나 워크트리를 만든 세션은 생성 직후, 작업을 넘기기 전에 해당 루트에서 `codegraph init -y . && codegraph sync .`를 실행한다. 작업을 넘길 때는 checkout 절대 경로와 첫 탐색 전 `codegraph status .` 확인 지시를 함께 전달한다.
- 첫 탐색 전에 checkout 루트에서 `codegraph status .`를 실행한다. `different git working tree` 경고가 한 줄이라도 있으면 상위 checkout의 인덱스를 읽는 상태이므로, 뒤에 나오는 `Index is up to date`는 무시한다. 이 경고가 있거나 인덱스가 없으면 해당 루트에서 `codegraph init -y . && codegraph sync .`를 실행하고 다시 확인한다. 이 경고 없이 인덱스가 최신일 때 탐색한다.
- pull·rebase·브랜치 전환 뒤에는 `codegraph sync .`를 실행한다. 상태 확인에서 인덱스가 최신이 아니어도 동기화한 뒤 탐색한다.
- `.codegraph/`의 DB·로그 등 생성물은 checkout마다 따로 두고 커밋하지 않는다. 디렉터리나 `.gitignore`가 존재하는 것만으로 인덱스가 있다고 판단하지 않는다.
- MCP나 CLI를 사용할 수 없거나 인덱스 없음 외의 `status` 오류 또는 `init`·`sync` 실패가 발생하면 이를 보고하고 텍스트 검색과 실제 파일로 확인한다. `different git working tree` 경고가 있는 상태의 결과로 변경 지점을 정하지 않는다. `SKILL.md`와 `references/`의 문서 등 인덱스에 없는 내용은 실제 파일에서 확인하고, 런타임에 조립되는 설정은 그래프만으로 동작을 단정하지 않는다.
