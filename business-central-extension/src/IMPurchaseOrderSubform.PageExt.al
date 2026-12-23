pageextension 50008 "IM Purchase Order Subform" extends "Purchase Order Subform"
{
    layout
    {
        addafter("Expected Receipt Date")
        {
            field(IMCarrierReceiptDate; CarrierReceiptDate)
            {
                ApplicationArea = All;
                Caption = 'Carrier-Based Receipt Date';
                Editable = false;
                ToolTip = 'The receipt date that current shipment tracking suggests, including inbound handling days. Use Accept Carrier Date to take it over.';
            }
            field(IMCarrierEta; CarrierEta)
            {
                ApplicationArea = All;
                Caption = 'Carrier ETA';
                Editable = false;
                ToolTip = 'The arrival date reported by the carrier.';
            }
        }
    }

    actions
    {
        addlast(processing)
        {
            action(IMAcceptCarrierDate)
            {
                ApplicationArea = All;
                Caption = 'Accept Carrier Date';
                Image = DateRange;
                ToolTip = 'Set the expected receipt date of this line to the carrier-based receipt date. Planning uses it at its next run.';

                trigger OnAction()
                var
                    ConfirmQst: Label 'Set the expected receipt date of line %1 to %2?', Comment = '%1 = line number, %2 = date';
                    NothingErr: Label 'There is no current carrier date for this line.';
                begin
                    CurrPage.SaveRecord();
                    LoadCarrierDates();
                    if CarrierReceiptDate = 0D then
                        Error(NothingErr);
                    if CarrierReceiptDate = Rec."Expected Receipt Date" then
                        exit;
                    if not Confirm(ConfirmQst, false, Rec."Line No.", CarrierReceiptDate) then
                        exit;
                    Rec.Validate("Expected Receipt Date", CarrierReceiptDate);
                    Rec.Modify(true);
                    CurrPage.Update(false);
                end;
            }
        }
    }

    var
        CarrierReceiptDate: Date;
        CarrierEta: Date;

    trigger OnAfterGetRecord()
    begin
        LoadCarrierDates();
    end;

    local procedure LoadCarrierDates()
    var
        Tracked: Record "IM Carrier ETA";
    begin
        CarrierReceiptDate := 0D;
        CarrierEta := 0D;
        // Users without the permission set still have to be able to open purchase orders.
        if not Tracked.ReadPermission() then
            exit;
        if not Tracked.Get(Rec."Document No.", Rec."Line No.") then
            exit;
        if Tracked."Expires At" <= CurrentDateTime() then
            exit;
        CarrierReceiptDate := Tracked."Proposed Receipt Date";
        CarrierEta := Tracked."Carrier ETA";
    end;
}
