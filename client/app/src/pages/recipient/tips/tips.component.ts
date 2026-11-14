import {Component, DestroyRef, HostListener, OnInit, inject} from "@angular/core";
import {takeUntilDestroyed} from "@angular/core/rxjs-interop";
import {HttpErrorResponse} from "@angular/common/http";
import {TranslatePipe} from "@ngx-translate/core";
import {AppConfigService} from "@app/services/root/app-config.service";
import {NgbDate, NgbModal, NgbTooltipModule} from "@ng-bootstrap/ng-bootstrap";
import {AppDataService} from "@app/app-data.service";
import {PreferenceResolver} from "@app/shared/resolvers/preference.resolver";
import {RTipsResolver} from "@app/shared/resolvers/r-tips-resolver.service";
import {UtilsService} from "@app/shared/services/utils.service";
import {TranslateService} from "@ngx-translate/core";
import {IDropdownSettings, NgMultiSelectDropDownModule} from "ng-multiselect-dropdown";
import {TokenResource} from "@app/shared/services/token-resource.service";
import {Router, RouterLink} from "@angular/router";
import {rtipResolverModel} from "@app/models/resolvers/rtips-resolver-model";
import {AuthenticationService} from "@app/services/helper/authentication.service";
import {Subject, catchError, concatMap, debounceTime, delay, from, map, of, retry, switchMap, tap, throwError, timer} from "rxjs";
import {HttpService} from "@app/shared/services/http.service";
import {RenderSchedulerService} from "@app/shared/services/render-scheduler.service";
import {formatDate, DatePipe} from "@angular/common";
import {FormsModule} from "@angular/forms";
import {DateRangeSelectorComponent} from "@app/shared/components/date-selector/date-selector.component";
import {PaginatedInterfaceComponent} from "@app/shared/components/paginated-interface/paginated-interface.component";
import {InsertReportComponent} from "@app/shared/modals/insert-report/insert-report.component";

@Component({
    selector: "src-tips",
    templateUrl: "./tips.component.html",
    standalone: true,
    imports: [TranslatePipe, DatePipe, FormsModule, NgMultiSelectDropDownModule, DateRangeSelectorComponent, NgbTooltipModule, PaginatedInterfaceComponent, RouterLink]
})
export class TipsComponent implements OnInit {
  protected authenticationService = inject(AuthenticationService);
  private appConfigServices = inject(AppConfigService);
  private router = inject(Router);
  protected RTips = inject(RTipsResolver);
  protected preferencesService = inject(PreferenceResolver);
  private modalService = inject(NgbModal);
  protected utils = inject(UtilsService);
  protected appDataService = inject(AppDataService);
  private translateService = inject(TranslateService);
  private tokenResourceService = inject(TokenResource);
  private httpService = inject(HttpService);
  private renderScheduler = inject(RenderSchedulerService);
  private destroyRef = inject(DestroyRef);

  // The reports whose contents, searched by the server, contain the search
  // text; the search on the contents failing, the list is searched on the
  // data it holds only
  searchMatches: ReadonlySet<string> | null = null;
  searchMatchesTerm = "";
  searchFailed = false;
  private searchText = new Subject<string>();

  selectedTips: string[] = [];
  filteredTips: rtipResolverModel[];
  reportDateFilter: [number, number] | null = null;
  updateDateFilter: [number, number] | null = null;
  expiryDateFilter: [number, number] | null = null;
  reportDateModel: { fromDate: NgbDate | null; toDate: NgbDate | null; } | null = null;
  updateDateModel: { fromDate: NgbDate | null; toDate: NgbDate | null; } | null = null;
  expiryDateModel: { fromDate: NgbDate | null; toDate: NgbDate | null; } | null = null;
  dropdownStatusModel: { id: number; label: string; }[] = [];
  dropdownStatusData: { id: number; label: string; }[] = [];
  dropdownContextModel: { id: number; label: string; }[] = [];
  dropdownContextData: { id: number; label: string; }[] = [];
  dropdownScoreModel: { id: number; label: string; }[] = [];
  dropdownScoreData: { id: number; label: string; }[] = [];
  sortKey: keyof rtipResolverModel = 'creation_date';
  sortReverse = true;
  // On a phone the headers that sort and filter are a bar shown on request
  showListControls = false;
  channelDropdownVisible = false;
  statusDropdownVisible = false;
  scoreDropdownVisible = false;
  index: number;
  date: { year: number; month: number };
  reportDatePicker = false;
  lastUpdatePicker = false;
  expirationDatePicker = false;
  dropdownSettings: IDropdownSettings = {
    idField: "id",
    textField: "label",
    itemsShowLimit: 5,
    allowSearchFilter: true,
    selectAllText: this.translateService.instant("Select all"),
    unSelectAllText: this.translateService.instant("Deselect all"),
    searchPlaceholderText: this.translateService.instant("Search")
  };

  ngOnInit() {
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
      this.router.navigate(["/recipient/home"]).then();
    } else {
      this.filteredTips = this.RTips.dataModel;
      // Reports may reference contexts that are hidden from the public listing;
      // resolve any missing ones so their metadata is available for display.
      this.appConfigServices.loadContexts(this.RTips.dataModel.map(tip => tip.context_id)).subscribe(() => {
        this.processTips();
      });
    }
  }

  selectAll() {
    this.selectedTips = [];
    this.filteredTips.forEach(tip => {
      if (tip.accessible) {
      this.selectedTips.push(tip.id);
      }
    });
  }

  deselectAll() {
    this.selectedTips = [];
  }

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

  sortBy(key: keyof rtipResolverModel): void {
    this.sortKey = key;
    this.sortReverse = !this.sortReverse;
  }

  ariaSort(key: keyof rtipResolverModel): string {
    if (this.sortKey !== key) {
      return 'none';
    }

    return this.sortReverse ? 'descending' : 'ascending';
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
    const uniqueKeys: string[] = [];

    for (const tip of this.RTips.dataModel) {
      tip.context = this.appDataService.contexts_by_id[tip.context_id];
      tip.context_name = tip.context?.name ?? '';
      tip.submissionStatusStr = this.utils.getSubmissionStatusText(tip.status, tip.substatus, this.appDataService.submissionStatuses);
      tip.lastUpdateRead = tip.last_access >= tip.update_date;
      if (!uniqueKeys.includes(tip.submissionStatusStr)) {
        uniqueKeys.push(tip.submissionStatusStr);
        this.dropdownStatusData.push({id: this.dropdownStatusData.length + 1, label: tip.submissionStatusStr});
      }
      if (!uniqueKeys.includes(tip.context_name)) {
        uniqueKeys.push(tip.context_name);
        this.dropdownContextData.push({id: this.dropdownContextData.length + 1, label: tip.context_name});
      }

      const scoreLabel = this.maskScore(tip.score);

      if (!uniqueKeys.includes(scoreLabel)) {
        uniqueKeys.push(scoreLabel);
        this.dropdownScoreData.push({id: this.dropdownScoreData.length + 1, label: scoreLabel});
      }
    }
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

  onChanged(model: { id: number; label: string; }[], type: string) {
    this.processTips();
    if (model.length > 0) {
      this.dropdownContextModel = [];
      this.dropdownStatusModel = [];
      this.dropdownScoreModel = [];

      if (type === "Score") {
        this.dropdownScoreModel = model;
      } else if (type === "Status") {
        this.dropdownStatusModel = model;
      } else if (type === "Context") {
        this.dropdownContextModel = model;
      }
    }
    this.applyFilter();
  }

  checkFilter(filter: { id: number; label: string; }[]) {
    return filter.length > 0;
  };

  resetFiltersStatus() {
    this.channelDropdownVisible = false;
    this.statusDropdownVisible = false;
    this.scoreDropdownVisible = false;
    this.reportDatePicker = false;
    this.lastUpdatePicker = false;
    this.expirationDatePicker = false;
  }

  toggleChannelDropdown() {
    this.resetFiltersStatus();
    this.channelDropdownVisible = !this.channelDropdownVisible;
  }

  toggleStatusDropdown() {
    this.resetFiltersStatus();
    this.statusDropdownVisible = !this.statusDropdownVisible;
  }

  toggleScoreDropdown() {
    this.resetFiltersStatus();
    this.scoreDropdownVisible = !this.scoreDropdownVisible;
  }

  orderbyCast(data: rtipResolverModel[]): rtipResolverModel[] {
    return data;
  }

  onReportFilterChange(event: { fromDate: string | null; toDate: string | null }) {
    this.processTips();
    const {fromDate, toDate} = event;
    if (!fromDate && !toDate) {
      this.reportDateFilter = null;
      this.closeAllDatePickers();
    }
    if (fromDate && toDate) {
      this.reportDateFilter = [new Date(fromDate).getTime(), new Date(toDate).getTime()];
    }
    this.applyFilter();
  }

  onUpdateFilterChange(event: { fromDate: string | null; toDate: string | null }) {
    this.processTips();
    const {fromDate, toDate} = event;
    if (!fromDate && !toDate) {
      this.updateDateFilter = null;
      this.closeAllDatePickers();
    }
    if (fromDate && toDate) {
      this.updateDateFilter = [new Date(fromDate).getTime(), new Date(toDate).getTime()];
    }
    this.applyFilter();
  }

  onExpiryFilterChange(event: { fromDate: string | null; toDate: string | null }) {
    this.processTips();
    const {fromDate, toDate} = event;
    if (!fromDate && !toDate) {
      this.expiryDateFilter = null;
      this.closeAllDatePickers();
    }
    if (fromDate && toDate) {
      this.expiryDateFilter = [new Date(fromDate).getTime(), new Date(toDate).getTime()];
    }
    this.applyFilter();
  }

  applyFilter() {
    this.filteredTips = this.utils.getStaticFilter(this.RTips.dataModel, this.dropdownStatusModel, "submissionStatusStr", this.translateService);
    this.filteredTips = this.utils.getStaticFilter(this.filteredTips, this.dropdownContextModel, "context_name", this.translateService);
    this.filteredTips = this.utils.getStaticFilter(this.filteredTips, this.dropdownScoreModel, "score", this.translateService);
    this.filteredTips = this.utils.getDateFilter(this.filteredTips, this.reportDateFilter, this.updateDateFilter, this.expiryDateFilter);
  }

  @HostListener("document:click", ["$event"])
  onClick(event: MouseEvent) {
    const clickedElement = event.target as HTMLElement;
    const isContainerClicked = clickedElement.classList.contains("ngb-datepicker-container") || clickedElement.classList.contains("dropdown-multi-select-container") ||
      clickedElement.closest(".ngb-datepicker-container") !== null || clickedElement.closest(".dropdown-multi-select-container") !== null;
    if (!isContainerClicked) {
      this.closeAllDatePickers();
    }
  }

  closeAllDatePickers() {
    this.reportDatePicker = false;
    this.lastUpdatePicker = false;
    this.expirationDatePicker = false;
    this.scoreDropdownVisible = false;
    this.channelDropdownVisible = false;
    this.statusDropdownVisible = false;
    this.reportDatePicker = false;
    this.lastUpdatePicker = false;
    this.expirationDatePicker = false;
  }

  exportToCsv(): void {
    this.utils.generateCSV('reports', this.getDataCsv());
  }

  getDataCsv(): any[] {
    const output = [...this.filteredTips];
    return output.map(tip => ({
      id: tip.id,
      progressive: tip.progressive,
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
