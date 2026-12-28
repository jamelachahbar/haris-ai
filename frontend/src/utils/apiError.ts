/** Shape of the axios/fetch errors surfaced by the panel catch blocks. */
export type ApiErrorLike = {
  message?: string;
  response?: { data?: { detail?: string } };
};
