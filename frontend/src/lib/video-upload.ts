import { parseApiError, formatSupportMessage } from "@/lib/api-error";


// Only surface the font search box once the list is long enough to need it.
export const FONT_SEARCH_THRESHOLD = 8;

type DirectUploadAuthorization = {
  directUpload: true;
  uploadUrl: string;
  headers: Record<string, string>;
};

type ProxyUploadAuthorization = {
  directUpload: false;
  reason: "signed_backend_auth_required";
};

type UploadAuthorization = DirectUploadAuthorization | ProxyUploadAuthorization;

const extractYouTubeVideoId = (value: string): string | null => {
  const input = value.trim();
  if (!input) return null;

  try {
    const parsed = new URL(input);
    const host = parsed.hostname.replace(/^www\./, "");

    if (host === "youtu.be") {
      const id = parsed.pathname.split("/").filter(Boolean)[0];
      return id && id.length === 11 ? id : null;
    }

    if (host === "youtube.com" || host === "m.youtube.com" || host === "music.youtube.com") {
      const fromSearch = parsed.searchParams.get("v");
      if (fromSearch && fromSearch.length === 11) {
        return fromSearch;
      }

      const pathParts = parsed.pathname.split("/").filter(Boolean);
      const embedId = ["embed", "shorts", "live"].includes(pathParts[0]) ? pathParts[1] : null;
      if (embedId && embedId.length === 11) {
        return embedId;
      }
    }
  } catch {
    return null;
  }

  return null;
};

export const getYouTubeThumbnailUrl = (value: string): string | null => {
  const videoId = extractYouTubeVideoId(value);
  return videoId ? `https://i.ytimg.com/vi/${videoId}/hqdefault.jpg` : null;
};

async function requestUploadAuthorization(): Promise<UploadAuthorization> {
  const response = await fetch("/api/upload/authorization", {
    method: "POST",
    cache: "no-store",
  });

  if (!response.ok) {
    const uploadError = await parseApiError(
      response,
      `Upload authorization error: ${response.status}`,
    );
    throw new Error(formatSupportMessage(uploadError));
  }

  return response.json() as Promise<UploadAuthorization>;
}

/** Sends the file itself (no form around it), so the backend writes it to disk once; `onProgress` gets 0..1. */
export async function uploadVideoFile(file: File, onProgress?: (fraction: number) => void): Promise<string> {
  const authorization = await requestUploadAuthorization();
  const response = await sendFile(
    `${authorization.directUpload ? authorization.uploadUrl : "/api/upload"}?name=${encodeURIComponent(file.name)}`,
    authorization.directUpload ? authorization.headers : {},
    file,
    onProgress,
  );

  if (!response.ok) {
    const fallbackMessage =
      response.status === 413
        ? "Uploaded file is too large."
        : `Upload error: ${response.status}`;
    throw new Error(formatSupportMessage(await parseApiError(response, fallbackMessage)));
  }

  const uploadResult = await response.json();
  if (typeof uploadResult.video_path !== "string" || !uploadResult.video_path) {
    throw new Error("Upload finished without a video path. Please try again.");
  }

  return uploadResult.video_path;
}

// XMLHttpRequest because fetch() can't say how much has been sent.
function sendFile(url: string, headers: Record<string, string>, file: File, onProgress?: (fraction: number) => void) {
  return new Promise<Response>((resolve, reject) => {
    const request = new XMLHttpRequest();
    request.open("POST", url);
    for (const [name, value] of Object.entries(headers)) request.setRequestHeader(name, value);
    request.setRequestHeader("Content-Type", "application/octet-stream");
    request.upload.onprogress = (event) => {
      if (event.lengthComputable && event.total) onProgress?.(event.loaded / event.total);
    };
    request.onload = () =>
      resolve(new Response(request.responseText, {
        status: request.status,
        headers: { "Content-Type": request.getResponseHeader("Content-Type") ?? "application/json" },
      }));
    request.onerror = () => reject(new Error("The upload was interrupted. Is there enough free disk space? Try again."));
    request.send(file);
  });
}
