import {HttpContextToken} from "@angular/common/http";

// A request made in background, of which the page handles the failure: it
// neither shows the loading panel nor the error banner
export const BACKGROUND_REQUEST = new HttpContextToken<boolean>(() => false);
