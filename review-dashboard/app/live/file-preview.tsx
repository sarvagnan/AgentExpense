import { Icon } from "../ui";
import { fileUrl, type Attachment } from "./api";

export function FilePreview({
  id,
  file,
  completed = false,
  completedUrl,
  note,
}: {
  id: string;
  file: Attachment;
  completed?: boolean;
  completedUrl?: string | null;
  note?: string;
}) {
  const document = !file.media_type.startsWith("image/");
  const kind = document ? file.original_name.split(".").at(-1)?.toUpperCase() || "File" : "Image";
  const src = completedUrl || fileUrl(id, file.id);
  const thumbSrc = `${src}${src.includes("?") ? "&" : "?"}thumb=1`;
  return (
    <>
      {!completed || completedUrl ? (
        <a
          className="attachment-preview"
          href={src}
          target="_blank"
          rel="noopener"
          aria-label={`Open ${file.original_name}`}
        >
          {document ? (
            <span className="pdf-page">
              <Icon name="source" />
              {kind}
            </span>
          ) : (
            <img src={thumbSrc} loading="lazy" decoding="async" alt="" />
          )}
        </a>
      ) : (
        <span className="pdf-page">
          <Icon name="source" />
          {document ? "PDF" : "Image"}
        </span>
      )}
      <span className="attachment-name">
        <span className="attachment-file" title={file.original_name}>
          {file.original_name}
        </span>
        <small>
          {Math.ceil(file.size / 1024)} KB
          {completed ? " · upload filed or removed after completion" : " · uploaded"}
        </small>
        {note && <small>{note}</small>}
      </span>
    </>
  );
}
