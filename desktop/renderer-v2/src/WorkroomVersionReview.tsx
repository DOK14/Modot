// 展示 Git 差异与版本化审查意见，复用差异视图的补丁交互。
import { DiffReview } from "./DiffReview";
import { toolExcerpt, type ToolHandoff } from "./ToolHandoff";
import { useUiLanguage } from "./UiLanguage";
import type { useWorkroomGitReview } from "./useWorkroomGitReview";

type VersionReviewProps = {
  workspace: string;
  review: ReturnType<typeof useWorkroomGitReview>["versionReview"];
  onHandoff: (value: ToolHandoff) => void;
};

export function WorkroomVersionReview({ workspace, review, onHandoff }: VersionReviewProps) {
  const { t } = useUiLanguage();
  const {
    diff, diffFile, staged, gitAction, reviewText, setReviewText, reviewLine, setReviewLine,
    reviews, revisionLabel, addReview, resolveReview, canResolve, canWriteViewedDiff,
  } = review;
  const displayedDiff = diff.data;
  const viewedRevision = displayedDiff?.revision;
  const stagePatch = (patch: string) => gitAction("stagePatch", [], {
    patch,
    expectedRevision: viewedRevision,
  });

  return (
    <div className="diff-view" data-select-scope="content" tabIndex={-1}>
      {diff.isError ? (
        <p role="alert">{t("差异读取失败。")}<button onClick={() => void diff.refetch()}>{t("重试")}</button></p>
      ) : diff.isPending ? (
        <p>选择文件查看差异</p>
      ) : (
        <>
          <DiffReview
            text={displayedDiff?.text || ""}
            staged={staged}
            truncated={!!displayedDiff?.truncated}
            onStage={canWriteViewedDiff ? stagePatch : undefined}
          />
          {displayedDiff?.truncated && <p>差异超过显示上限，请在外部工具查看。</p>}
          {displayedDiff && canWriteViewedDiff && (
            <>
              {diffFile && !staged && (
                <button disabled={displayedDiff.truncated} onClick={() => stagePatch(displayedDiff.text)}>
                  暂存当前文件完整补丁
                </button>
              )}
              <button disabled={!diffFile} onClick={() => {
                if (confirm("撤回当前文件的未暂存内容？后端将先备份。"))
                  void gitAction("revert", [diffFile], { confirm: true, expectedRevision: viewedRevision });
              }}>
                备份并撤回未暂存改动
              </button>
              <div className="review-form">
                <input
                  type="number"
                  min={1}
                  aria-label="审查行号"
                  value={reviewLine}
                  onChange={(event) => setReviewLine(Number(event.target.value))}
                />
                <input
                  placeholder="记录此版本的问题与审查意见"
                  value={reviewText}
                  onChange={(event) => setReviewText(event.target.value)}
                />
                <button onClick={addReview}>记录发现</button>
              </div>
            </>
          )}
          {reviews.data?.reviews.map((finding) => (
            <div className="finding" key={finding.id}>
              <span>{revisionLabel(finding.revision)} · {finding.path}:{finding.line}</span>
              <p>{finding.text}</p>
              <small>{finding.state || "open"}{finding.resolution ? " · " + finding.resolution : ""}</small>
              {canResolve && <button onClick={() => {
                const reason = prompt("记录本次复核依据");
                if (reason) void resolveReview(finding, reason);
              }}>
                {finding.state === "resolved" ? "重新打开" : "标记已复核"}
              </button>}
              <button onClick={() => onHandoff(toolExcerpt("审查发现", {
                workspace, path: finding.path, line: finding.line, revision: finding.revision,
              }, finding.text))}>
                交给会话
              </button>
            </div>
          ))}
        </>
      )}
    </div>
  );
}
