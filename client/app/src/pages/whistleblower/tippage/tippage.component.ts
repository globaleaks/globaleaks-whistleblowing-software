import {Component, OnInit, inject} from "@angular/core";
import {RenderSchedulerService} from "@app/shared/services/render-scheduler.service";
import {AppConfigService} from "@app/services/root/app-config.service";
import {WbTipResolver} from "@app/shared/resolvers/wb-tip-resolver.service";
import {FieldUtilitiesService} from "@app/shared/services/field-utilities.service";
import {ActivatedRoute} from "@angular/router";
import {HttpService} from "@app/shared/services/http.service";
import {WbtipService} from "@app/services/helper/wbtip.service";
import {AppDataService} from "@app/app-data.service";
import {UtilsService} from "@app/shared/services/utils.service";
import {Children, WbTipData} from "@app/models/whistleblower/wb-tip-data";
import {Answers, Questionnaire} from "@app/models/receiver/receiver-tip-data";
import {WhistleblowerIdentity} from "@app/models/app/shared-public-model";
import {NgbModal, NgbTooltipModule} from "@ng-bootstrap/ng-bootstrap";
import {TipAuditLogComponent} from "@app/shared/modals/tip-audit-log/tip-audit-log.component";
import {TipAdditionalQuestionnaireInviteComponent} from "@app/shared/partials/tip-additional-questionnaire-invite/tip-additional-questionnaire-invite.component";
import {TipInfoComponent} from "@app/shared/partials/tip-info/tip-info.component";
import {TipReceiverListComponent} from "@app/shared/partials/tip-receiver-list/tip-receiver-list.component";
import {TipQuestionnaireAnswersComponent} from "@app/shared/partials/tip-questionnaire-answers/tip-questionnaire-answers.component";
import {WhistleblowerIdentityComponent} from "@app/shared/partials/whistleblower-identity/whistleblower-identity.component";
import {TipFilesWhistleblowerComponent} from "@app/shared/partials/tip-files-whistleblower/tip-files-whistleblower.component";
import {WidgetWbFilesComponent} from "@app/shared/partials/widget-wbfiles/widget-wb-files.component";
import {TipCommentsComponent} from "@app/shared/partials/tip-comments/tip-comments.component";
import {TranslatePipe} from "@ngx-translate/core";
@Component({
    selector: "src-tippage",
    templateUrl: "./tippage.component.html",
    standalone: true,
    imports: [TipAdditionalQuestionnaireInviteComponent, TipInfoComponent, TipReceiverListComponent, NgbTooltipModule, TipQuestionnaireAnswersComponent, WhistleblowerIdentityComponent, TipFilesWhistleblowerComponent, WidgetWbFilesComponent, TipCommentsComponent, TranslatePipe]
})
export class TippageComponent implements OnInit {
  private readonly renderScheduler = inject(RenderSchedulerService);
  private readonly modalService = inject(NgbModal);
  private readonly fieldUtilities = inject(FieldUtilitiesService);
  private readonly appConfigService = inject(AppConfigService);
  private readonly wbTipResolver = inject(WbTipResolver);
  private readonly fieldUtilitiesService = inject(FieldUtilitiesService);
  protected utilsService = inject(UtilsService);
  protected appDataService = inject(AppDataService);
  private readonly activatedRoute = inject(ActivatedRoute);
  private readonly httpService = inject(HttpService);
  protected wbTipService = inject(WbtipService);

  fileUploadUrl: string;
  answers = {};
  uploads: Record<string, any> = {};
  score = 0;
  sendingIdentity = false;
  ctx: string;
  rows: Children[];
  questionnaire: any;
  questionnaires: Questionnaire[];

  protected tip: WbTipData;

  submission: any;

  ngOnInit() {
    const wpTip = this.wbTipResolver.dataModel;
    if (wpTip) {
      // The report's context may be hidden from the public listing; resolve it
      // on demand so its metadata is available for display.
      this.appConfigService.loadContext(wpTip.context_id).subscribe(() => {
        this.initializeTip(wpTip);
      });
    } else {
      this.utilsService.reloadCurrentRoute();
    }
  }

  private initializeTip(wpTip: WbTipData) {
    this.wbTipService.initialize(wpTip);
    this.tip = this.wbTipService.tip;
    this.tip.identity_provided = this.tip.data.whistleblower_identity !== undefined;
    this.submission = { submission: this.tip, identity_provided: this.tip.identity_provided };

    this.activatedRoute.queryParams.subscribe(params => {
      this.tip.tip_id = params["tip_id"];
    });

    this.fileUploadUrl = "api/whistleblower/wbtip/wbfiles";
    this.tip.context = this.appDataService.contexts_by_id[this.tip.context_id];

    this.tip.receivers_by_id = this.utilsService.array_to_map(this.tip.receivers);
    this.score = this.tip.score;
    this.ctx = "wbtip";
    this.preprocessTipAnswers(this.tip);

    this.tip.submissionStatusStr = this.utilsService.getSubmissionStatusText(this.tip.status, this.tip.substatus, this.appDataService.submissionStatuses);
    if (this.tip.receivers.length === 1 && this.tip.msg_receiver_selected === null) {
      this.tip.msg_receiver_selected = this.tip.msg_receivers_selector[0]?.key ?? null;
    }
  }

  filterNotTriggeredField(parent: any, field: any, answers: Answers | WhistleblowerIdentity, partOfIdentityQuestion: boolean) {
    let i;
    partOfIdentityQuestion = partOfIdentityQuestion || (parent && parent.template_id === 'whistleblower_identity');
    if (this.fieldUtilities.isFieldTriggered(parent, field, answers, this.submission.submission.identity_provided, partOfIdentityQuestion)) {
      for (i = 0; i < field.children.length; i++) {
        this.filterNotTriggeredField(field, field.children[i], answers, partOfIdentityQuestion);
      }
    }
  };

  preprocessTipAnswers(tip: WbTipData) {
    let i, j, k, step;

    for (let x = tip.questionnaires.length - 1; x >= 0; x--) {
      this.questionnaire = tip.questionnaires[x];
      this.fieldUtilities.parseQuestionnaire(this.questionnaire, {fields: [], fields_by_id: {}, options_by_id: {}});

      for (i = 0; i < this.questionnaire.steps.length; i++) {
        step = this.questionnaire.steps[i];
        if (this.fieldUtilities.isFieldTriggered(null, step, this.questionnaire.answers, this.submission.submission.identity_provided, false)) {
          for (j = 0; j < step.children.length; j++) {
            this.filterNotTriggeredField(step, step.children[j], this.questionnaire.answers, false);
          }
        }
      }

      for (i = 0; i < this.questionnaire.steps.length; i++) {
        step = this.questionnaire.steps[i];
        j = step.children.length;
        while (j--) {
          if (step.children[j]["template_id"] === "whistleblower_identity") {
            this.tip.whistleblower_identity_field = step.children[j];
            this.tip.whistleblower_identity_field.enabled = true;
            step.children.splice(j, 1);

            this.questionnaire = {
              steps: [{...this.tip.whistleblower_identity_field}]
            };

            this.tip.fields = this.questionnaire.steps[0].children;
            this.rows = this.fieldUtilities.splitRows(this.tip.fields);
            this.fieldUtilities.onAnswersUpdate(this);

            for (k = 0; k < this.tip.whistleblower_identity_field.children.length; k++) {
              this.filterNotTriggeredField(this.tip.whistleblower_identity_field, this.tip.whistleblower_identity_field.children[k], this.submission.submission.identity_provided, true);
            }
          }
        }
      }
    }
  }

  uploading() {
    return this.utilsService.isUploading(this.uploads);
  }

  calculateEstimatedTime() {
    let timeRemaining = 0;
    if (this.uploads) {
      for (const key in this.uploads) {
        const flow = this.uploads[key]?.flowJs ?? this.uploads[key];
        if (flow) {
          timeRemaining += flow.timeRemaining();
        }
      }
    }
    if (!isFinite(timeRemaining)) {
      timeRemaining = 0;
    }
    return timeRemaining;
  }

  calculateProgress() {
    let progress = 0;
    if (this.uploads) {
      for (const key in this.uploads) {
        const flow = this.uploads[key]?.flowJs ?? this.uploads[key];
        if (flow) {
          progress += flow.progress();
        }
      }
    }
    if (!isFinite(progress)) {
      progress = 0;
    }
    return progress;
  }

  provideIdentityInformation() {
    // Sent once: every click started its own wait for the uploads, each one
    // sending the identity and notifying the recipients again
    if (this.sendingIdentity) {
      return;
    }

    this.sendingIdentity = true;

    this.utilsService.resumeFileUploads(this.uploads);

    const intervalId = setInterval(() => {
      // Upload progress is polled outside change detection: render it.
      this.renderScheduler.schedule();

      if (this.utilsService.isUploading(this.uploads)) {
        return;
      }

      // A file whose upload failed would be missing from the identity: stop here, so
      // that the user can upload the file again or remove it and then submit.
      if (this.utilsService.hasFailedUploads(this.uploads)) {
        clearInterval(intervalId);
        this.sendingIdentity = false;
        return;
      }

      // Stop polling before the request starts: stopped only on its response, every
      // tick elapsed in the meantime sent the identity once more.
      clearInterval(intervalId);

      this.httpService.whistleBlowerIdentityUpdate({
        "identity_field_id": this.tip.whistleblower_identity_field.id,
        "identity_field_answers": this.answers
      }).subscribe({
          next: () => {
            this.sendingIdentity = false;
            this.reload();
          },
          error: () => {
            // The page is not reloaded, preserving the answers given
            this.sendingIdentity = false;
          }
        }
      );

    }, 100);

  }

  reload() {
    this.wbTipResolver.reload(() => {
      this.utilsService.reloadCurrentRoute();
    });
  }

  onFormChange() {
    this.fieldUtilitiesService.onAnswersUpdate(this);
  }

  shouldShowAdditionalQuestionnaire(): boolean {
    const tip = this.wbTipService.tip;

    // The report carries the additional questionnaire asked, and none once answered or withdrawn
    return tip?.status !== 'closed' && !!tip?.additional_questionnaire;
  }

  /**
   * The log of the report is read by the whistleblower as it is read by the
   * recipients: the report it holds is what the fingerprints of its objects
   * are resolved from
   */
  openLogsModal() {
    const modalRef = this.modalService.open(TipAuditLogComponent, {
      size: "xl",
      backdrop: "static",
      keyboard: false
    });

    modalRef.componentInstance.tipId = this.wbTipService.tip.id;
    modalRef.componentInstance.tipData = this.wbTipService.tip;
    modalRef.componentInstance.usersData = this.wbTipService.tip?.receivers || [];
  }
}
