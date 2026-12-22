// A server's answer to the request for a PDF, whether the background page asked or a helper tab in a container.
export interface AnswerHead {
  url: string; // where the answer finally came from
  ok: boolean;
  status: number;
  type: string;
  length: number; // as announced; 0 if it was not
}
export interface Answer extends AnswerHead {
  read(): Promise<Uint8Array | undefined>; // the next piece of the body; undefined at its end
}

// Between the background page and the helper tab: the first request carries the address, each later one asks for a piece.
export const HELPER_PORT = "pdf-helper:";
export interface HelperRequest {
  url?: string;
}
export interface HelperReply {
  head?: AnswerHead;
  chunk?: Uint8Array;
  failed?: boolean;
}

export function answerOf(res: Response): Answer {
  const reader = res.body?.getReader();
  return {
    url: res.url,
    ok: res.ok,
    status: res.status,
    type: res.headers.get("content-type") ?? "",
    length: Number(res.headers.get("content-length")) || 0,
    read: async () => (await reader?.read())?.value,
  };
}
