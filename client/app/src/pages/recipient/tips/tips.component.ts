import {Component, DestroyRef, HostListener, OnInit, inject} from "@angular/core";
import {takeUntilDestroyed} from "@angular/core/rxjs-interop";
import {HttpErrorResponse} from "@angular/common/http";
import {TranslatePipe} from "@ngx-translate/core";
import {AppConfigService} from "@app/services/root/app-config.service";
import {NgbModal, NgbTooltipModule} from "@ng-bootstrap/ng-bootstrap";
import {AppDataService} from "@app/app-data.service";
import {PreferenceResolver} from "@app/shared/resolvers/preference.resolver";
import {RTipsResolver} from "@app/shared/resolvers/r-tips-resolver.service";
import {UtilsService} from "@app/shared/services/utils.service";
import {TranslateService} from "@ngx-translate/core";
import {TokenResource} from "@app/shared/services/token-resource.service";
import {Router, RouterLink} from "@angular/router";
import {rtipResolverModel} from "@app/models/resolvers/rtips-resolver-model";
import {AuthenticationService} from "@app/services/helper/authentication.service";
import {WebsocketService} from "@app/services/helper/websocket.service";
import {Subject, catchError, concatMap, debounceTime, delay, from, map, of, retry, switchMap, tap, throwError, timer} from "rxjs";
import {RenderSchedulerService} from "@app/shared/services/render-scheduler.service";
import {formatDate, DatePipe} from "@angular/common";
import {FormsModule} from "@angular/forms";
import {PaginatedInterfaceComponent} from "@app/shared/components/paginated-interface/paginated-interface.component";
import {TableHeaderComponent} from "@app/shared/components/table/table-header.component";
import {TableFilterOption, TableState} from "@app/shared/components/table/table-state";
import {HttpService} from "@app/shared/services/http.service";
import {InsertReportComponent} from "@app/shared/modals/insert-report/insert-report.component";

@Component({
    selector: "src-tips",
    templateUrl: "./tips.component.html",
    standalone: true,
    imports: [TranslatePipe, DatePipe, FormsModule, NgbTooltipModule, PaginatedInterfaceComponent, RouterLink, TableHeaderComponent]
})
export class TipsComponent implements OnInit {
  protected authenticationService = inject(AuthenticationService);
  protected httpService = inject(HttpService);
  private readonly appConfigServices = inject(AppConfigService);
  private readonly router = inject(Router);
  protected RTips = inject(RTipsResolver);
  protected preferencesService = inject(PreferenceResolver);
  private readonly modalService = inject(NgbModal);
  protected utils = inject(UtilsService);
  protected appDataService = inject(AppDataService);
  private readonly translateService = inject(TranslateService);
  private readonly tokenResourceService = inject(TokenResource);
  private readonly websocketService = inject(WebsocketService);
  private readonly renderScheduler = inject(RenderSchedulerService);
  private readonly destroyRef = inject(DestroyRef);

  // The reports whose contents, searched by the server, contain the search
  // text; the search on the contents failing, the list is searched on the
  // data it holds only
  searchMatches: ReadonlySet<string> | null = null;
  searchMatchesTerm = "";
  searchFailed = false;
  private readonly searchText = new Subject<string>();

  selectedTips: string[] = [];
  // On a phone the headers that sort and filter are a panel shown on request
  showListControls = false;
  updateAvailable = false;
  index: number;
  date: { year: number; month: number };

  channelOptions: TableFilterOption[] = [];
  statusOptions: TableFilterOption[] = [];
  scoreOptions: TableFilterOption[] = [];

  readonly table = new TableState<rtipResolverModel>({
    orderBy: "creation_date",
    orderDesc: true,
    filters: {
      context_name: {type: "select"},
      submissionStatusStr: {type: "select"},
      score: {type: "select"},
      creation_date: {type: "daterange"},
      update_date: {type: "daterange"},
      expiration_date: {type: "daterange"}
    }
  });

  ngOnInit() {
    this.websocketService.connect();
    this.destroyRef.onDestroy(() => this.appDataService.notice = "");
    this.websocketService.events.pipe(takeUntilDestroyed(this.destroyRef)).subscribe(() => {
      this.updateAvailable = true;
      this.appDataService.notice = "Refresh the page to see the new contents.";
      this.utils.scrollToTop();
    });

    this.searchText.pipe(
      map(text => text.trim().toLowerCase()),
      debounceTime(300),
      switchMap(term => !term ? of({term, ids: [] as string[], failed: false}) :
        this.httpService.searchReceiverTips(term).pipe(
          // A server unreachable or failing is asked again; a refusal is not
          retry({
            count: 2,
            delay: (error: HttpErrorResponse, count: number) =>
              error.status === 0 || error.status >= 500 ? timer(1000 * count) : throwError(() => error)
          }),
          map(ids => ({term, ids, failed: false})),
          catchError(() => of({term, ids: [] as string[], failed: true}))
        )),
      takeUntilDestroyed(this.destroyRef)
    ).subscribe(({term, ids, failed}) => {
      this.searchMatchesTerm = term;
      this.searchMatches = new Set(ids);
      this.searchFailed = failed;
      this.renderScheduler.schedule();
    });

    if (!this.RTips.dataModel) {
      void this.router.navigate(["/recipient/home"]);
    } else {
      // Reports may reference contexts that are hidden from the public listing;
      // resolve any missing ones so their metadata is available for display.
      this.appConfigServices.loadContexts(this.RTips.dataModel.map(tip => tip.context_id)).subscribe(() => {
        this.processTips();
      });
      this.table.setItems(this.RTips.dataModel);
    }
  }

  selectAll() {
    this.selectedTips = [];
    this.table.result.forEach(tip => {
      if (tip.accessible) {
      this.selectedTips.push(tip.id);
      }
    });
  }

  deselectAll() {
    this.selectedTips = [];
  }

  filterNewOrUpdated = (obj: { updated?: boolean }) => !!obj.updated;

  exportTips() {
    const selectedTips = [...this.selectedTips];
    this.appDataService.updateShowLoadingPanel(true);

    from(selectedTips)
      .pipe(
        concatMap((tipId: string) =>
          from(this.tokenResourceService.getWithProofOfWork()).pipe(
            tap((token: any) => {
              const url = `api/recipient/rtips/${tipId}/export?token=${token.id}:${token.answer}`;
              window.open(url);
            }),
	    delay(500)
          )
        )
      )
      .subscribe({
        error: (error) => {
          console.error("Export failed", error);
          this.appDataService.updateShowLoadingPanel(false);
        },
        complete: () => {
          this.appDataService.updateShowLoadingPanel(false);
        }
      });
  }

  onSearchChange(text: string) {
    // The matches of another text are not shown while those of this one are awaited
    if (text.trim().toLowerCase() !== this.searchMatchesTerm) {
      this.searchMatches = null;
    }

    this.searchText.next(text);
  }

  reload() {
    this.updateAvailable = false;
    this.appDataService.notice = "";
    this.RTips.reload();
  }

  tipSwitch(id: string): void {
    this.index = this.selectedTips.indexOf(id);
    if (this.index > -1) {
      this.selectedTips.splice(this.index, 1);
    } else {
      this.selectedTips.push(id);
    }
  }

  isSelected(id: string): boolean {
    return this.selectedTips.indexOf(id) !== -1;
  }

  // The report opens from the link of its row, and from anywhere else on the
  // row with a click or with Enter, except on the controls the row holds: the
  // selection box keeps the click for itself and leaves Enter to the row
  openTip(event: Event, tip: rtipResolverModel): void {
    const controls = event instanceof KeyboardEvent ? 'a, button' : 'a, button, input';

    if (tip.accessible && !(event.target as HTMLElement).closest(controls)) {
      this.utils.go('/reports/' + tip.id);
    }
  }

  // The report is entered on the site itself: the channel it is filed on is
  // chosen in the modal, which composes the questionnaire of that channel
  enterReport() {
    const modalRef = this.modalService.open(InsertReportComponent, {
      size: 'xl',
      backdrop: 'static',
      keyboard: false
    });
    modalRef.componentInstance.title = "Enter a report";
    modalRef.result.then(
      () => this.reload(),
      // A modal closed without a report changes nothing to reload
      () => undefined
    );
  }

  processTips() {
    const statuses = new Set<string>();
    const channels = new Set<string>();
    const scores = new Set<number>();
    const receiverMap = new Map(this.appDataService.public.receivers.map(r => [r.id, r.name || ""]));

    for (const tip of this.RTips.dataModel) {
      tip.context = this.appDataService.contexts_by_id[tip.context_id];
      tip.context_name = tip.context?.name ?? tip.context_name ?? '';
      // A request reports the outcome of the request itself and not the
      // status of any report
      tip.submissionStatusStr = tip.type === "request" && (tip.allow_transmission || tip.status === "closed") ?
        this.translateService.instant(tip.allow_transmission ? "Authorized" : "Denied") :
        this.utils.getSubmissionStatusText(tip.status, tip.substatus, this.appDataService.submissionStatuses);

      statuses.add(tip.submissionStatusStr);
      channels.add(tip.context_name);
      scores.add(tip.score);
      tip.lastUpdateRead = tip.last_access >= tip.update_date;
      tip.receiver_names = tip.receiver_ids.map(id => receiverMap.get(id) || "").filter(Boolean).join("\n");
    }

    // The options are matched on the value held by the report, not on their
    // label: the label follows the language of the interface, the value does not
    this.statusOptions = Array.from(statuses, status => ({id: status, label: status}));
    this.channelOptions = Array.from(channels, channel => ({id: channel, label: channel}));
    this.scoreOptions = Array.from(scores, score => ({id: score, label: this.maskScore(score)}));
  }

  maskScore(score: number) {
    if (score === 1) {
      return this.translateService.instant("Low");
    } else if (score === 2) {
      return this.translateService.instant("Medium");
    } else if (score === 3) {
      return this.translateService.instant("High");
    } else {
      return this.translateService.instant("None");
    }
  }

  @HostListener("document:click", ["$event"])
  onClick(event: MouseEvent) {
    const clickedElement = event.target as HTMLElement;
    const isContainerClicked = clickedElement.classList.contains("ngb-datepicker-container") || clickedElement.classList.contains("dropdown-multi-select-container") ||
      clickedElement.closest(".ngb-datepicker-container") !== null || clickedElement.closest(".dropdown-multi-select-container") !== null;
    if (!isContainerClicked) {
      this.table.openFilter = "";
    }
  }


  exportToCsv(): void {
    this.utils.generateCSV('reports', this.getDataCsv());
  }

  getDataCsv(): any[] {
    const output = [...this.table.result];
    return output.map(tip => ({
      id: tip.id,
      progressive: tip.channel_progressive,
      important: tip.important,
      context_name: tip.context_name,
      label: tip.label,
      status: tip.submissionStatusStr,
      creation_date: formatDate(tip.creation_date, 'dd-MM-yyyy HH:mm', 'en-US'),
      update_date: formatDate(tip.update_date, 'dd-MM-yyyy HH:mm', 'en-US'),
      expiration_date: formatDate(tip.expiration_date, 'dd-MM-yyyy HH:mm', 'en-US'),
      last_access: formatDate(tip.last_access, 'dd-MM-yyyy HH:mm', 'en-US'),
      subscription: tip.subscription === 0 ? 'Not subscribed' : tip.subscription === 1 ? 'Subscribed' : 'Sottoscritta successivamente',
      receiver_count: tip.receiver_count
    }));
  }

  getDataCsvHeaders(): string[] {
    return [
      'Id',
      'Sequential',
      'Important',
      'Reminder',
      'Channel',
      'Label',
      'Report Status',
      'Date of Report',
      'Last Update',
      'Expiration date',
      'Last Access',
      'Subscription',
      'Number of Recipients'
    ].map(header => header ? this.translateService.instant(header) : '');
  }
}
