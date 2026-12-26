// 呈现对话正文内可一键复制与切换源码的已渲染 Markdown 文本块。
// 主要引用方为 `Message.tsx` 中的 `MarkdownPre`。
import {
  Component,
  memo,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { CodeBlock } from "./CodeBlock";
import { CopyActionButton, markdownToPlainText } from "./CopyActionButton";
import {
  EvidenceAction,
  InsideTableCell,
  MarkdownBody,
  MarkdownEmbedDepth,
  ProsePaint,
} from "./Message";
import {
  appendMarkdown,
  draftMarkdownPrefix,
  planDraftMarkdown,
  type MarkdownStream,
} from "./streamingMarkdown";
import { UiIcon } from "./UiIcon";
import { useUiLanguage } from "./UiLanguage";

const PREVIEW_THROTTLE_MS = 120;

type ErrorBoundaryProps = {
  fallback: ReactNode;
  resetKey: boolean;
  children: ReactNode;
};

type ErrorBoundaryState = {
  hasError: boolean;
};

class MarkdownBlockErrorBoundary extends Component<ErrorBoundaryProps, ErrorBoundaryState> {
  state: ErrorBoundaryState = { hasError: false };

  static getDerivedStateFromError(): ErrorBoundaryState {
    return { hasError: true };
  }

  componentDidUpdate(prevProps: ErrorBoundaryProps) {
    if (this.state.hasError && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ hasError: false });
    }
  }

  render() {
    return this.state.hasError ? this.props.fallback : this.props.children;
  }
}

function MarkdownBlockPreview({ source, streaming }: { source: string; streaming: boolean }) {
  const embedDepth = useContext(MarkdownEmbedDepth);
  const committed = useRef<MarkdownStream>(undefined);
  const wasStreamed = useRef(false);
  if (streaming) wasStreamed.current = true;

  const draft = useMemo(() => {
    if (!streaming) return { text: source, suffix: "" };
    const plan = planDraftMarkdown(source, true);
    return draftMarkdownPrefix(source, plan.available, plan);
  }, [source, streaming]);

  const keepPartitions = streaming || (wasStreamed.current && !!committed.current);
  const live = keepPartitions
    ? appendMarkdown(committed.current, draft.text, streaming ? draft.suffix : "", streaming)
    : undefined;

  useLayoutEffect(() => {
    committed.current = live;
  }, [live]);

  const stable = live?.stable;
  const stableBodies = useMemo(
    () =>
      stable?.map(part => (
        <MarkdownBody
          key={part.start}
          tree={part.tree}
          streaming={false}
          evidence={false}
          preserveLineBreaks={false}
        />
      )) ?? [],
    [stable],
  );

  return (
    <MarkdownEmbedDepth.Provider value={embedDepth + 1}>
      <EvidenceAction.Provider value={undefined}>
        <ProsePaint.Provider value={undefined}>
          <InsideTableCell.Provider value={false}>
            <div className="message-reading message-md-reading">
              {live ? (
                [
                  ...stableBodies,
                  <MarkdownBody
                    key={live.tail.start}
                    tree={live.tail.tree}
                    streaming={streaming}
                    evidence={false}
                    preserveLineBreaks={false}
                  />,
                ]
              ) : (
                <MarkdownBody
                  key={0}
                  text={source}
                  streaming={false}
                  evidence={false}
                  preserveLineBreaks={false}
                />
              )}
            </div>
          </InsideTableCell.Provider>
        </ProsePaint.Provider>
      </EvidenceAction.Provider>
    </MarkdownEmbedDepth.Provider>
  );
}

export const MarkdownBlock = memo(function MarkdownBlock({
  source,
  streaming = false,
}: {
  source: string;
  streaming?: boolean;
}) {
  const { t } = useUiLanguage();
  const [mode, setMode] = useState<"preview" | "source">("preview");
  const [wrap, setWrap] = useState(false);

  const latestSource = useRef(source);
  latestSource.current = source;
  const getLatestSource = useCallback(() => latestSource.current, []);
  const getLatestPlainText = useCallback(() => markdownToPlainText(latestSource.current), []);

  const [throttledSource, setThrottledSource] = useState(source);
  const lastFlushAt = useRef(typeof performance !== "undefined" ? performance.now() : 0);
  const timerRef = useRef<number | undefined>(undefined);

  const switchToPreview = useCallback(() => {
    if (timerRef.current !== undefined) {
      window.clearTimeout(timerRef.current);
      timerRef.current = undefined;
    }
    setThrottledSource(latestSource.current);
    lastFlushAt.current = typeof performance !== "undefined" ? performance.now() : 0;
    setMode("preview");
  }, []);

  const switchToSource = useCallback(() => {
    if (timerRef.current !== undefined) {
      window.clearTimeout(timerRef.current);
      timerRef.current = undefined;
    }
    setMode("source");
  }, []);

  useEffect(() => {
    if (!streaming) {
      if (timerRef.current !== undefined) {
        window.clearTimeout(timerRef.current);
        timerRef.current = undefined;
      }
      setThrottledSource(source);
      lastFlushAt.current = typeof performance !== "undefined" ? performance.now() : 0;
      return;
    }
    if (mode !== "preview") return;
    if (source === throttledSource) return;
    if (timerRef.current !== undefined) return;
    const now = typeof performance !== "undefined" ? performance.now() : 0;
    const delay = Math.max(0, PREVIEW_THROTTLE_MS - (now - lastFlushAt.current));
    timerRef.current = window.setTimeout(() => {
      timerRef.current = undefined;
      lastFlushAt.current = typeof performance !== "undefined" ? performance.now() : 0;
      setThrottledSource(latestSource.current);
    }, delay);
  }, [source, streaming, mode, throttledSource]);

  useEffect(
    () => () => {
      if (timerRef.current !== undefined) {
        window.clearTimeout(timerRef.current);
        timerRef.current = undefined;
      }
    },
    [],
  );

  const previewSource = streaming ? throttledSource : source;
  const fallback = <CodeBlock text={source} language="markdown" streaming={streaming} />;

  return (
    <MarkdownBlockErrorBoundary resetKey={streaming} fallback={fallback}>
      <div className="message-md-block" data-md-mode={mode}>
        <div className="message-md-toolbar">
          <span className="message-md-title">
            <UiIcon name="document" size="sm" />
            <span>Markdown</span>
            {streaming && <span className="message-md-live-dot" aria-hidden="true" />}
          </span>
          <div className="message-md-actions">
            <div className="message-md-mode-group" role="group" aria-label={t("视图模式")}>
              <button
                type="button"
                className="message-md-mode-btn"
                aria-pressed={mode === "preview"}
                onClick={switchToPreview}
              >
                {t("预览")}
              </button>
              <button
                type="button"
                className="message-md-mode-btn"
                aria-pressed={mode === "source"}
                onClick={switchToSource}
              >
                {t("源码")}
              </button>
            </div>
            {mode === "source" && (
              <button
                type="button"
                className="message-code-wrap-btn"
                aria-pressed={wrap}
                onClick={() => setWrap(value => !value)}
              >
                {t("换行")}
              </button>
            )}
            <CopyActionButton
              text={getLatestSource}
              label={t("复制 Markdown")}
              toastTitle={t("已复制 Markdown 原文")}
              toastId="copy-markdown-block"
              className="message-code-copy-btn"
            />
            <CopyActionButton
              text={getLatestPlainText}
              label={t("复制纯文本")}
              toastTitle={t("已复制纯文本")}
              toastId="copy-markdown-block-plain"
              icon="plain-text"
              className="message-code-copy-btn"
            />
          </div>
        </div>
        {mode === "preview" ? (
          <div className="message-md-body">
            <MarkdownBlockPreview source={previewSource} streaming={streaming} />
          </div>
        ) : (
          <div className="message-md-body message-md-source">
            <CodeBlock
              text={source}
              language="markdown"
              streaming={streaming}
              hideToolbar
              wrap={wrap}
            />
          </div>
        )}
      </div>
    </MarkdownBlockErrorBoundary>
  );
});
